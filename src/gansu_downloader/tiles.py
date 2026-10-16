from __future__ import annotations

import math
import os
import threading
import time
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import requests
from requests.adapters import HTTPAdapter
from PIL import Image


WAYBACK_SERVICE = (
    "https://wayback.maptiles.arcgis.com/arcgis/rest/services/"
    "World_Imagery/MapServer"
)
ORIGIN_SHIFT = 20037508.342789244
INITIAL_RESOLUTION = 156543.03392804097
TILE_SIZE = 256
SESSION_POOL_SIZE = 32
TILE_STREAM_CHUNK_SIZE = 64 * 1024
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

_thread_local = threading.local()
_URL_VARIANT_PREFERENCE: dict[str, int] = {}
_url_variant_lock = threading.Lock()


@dataclass
class TileDownloadStats:
    """Thread-safe counters for network behavior and cache effectiveness."""

    requested_tiles: int = 0
    cache_hits: int = 0
    downloaded_tiles: int = 0
    downloaded_bytes: int = 0
    retries: int = 0
    http_403: int = 0
    http_429: int = 0
    http_5xx: int = 0
    connection_errors: int = 0
    failed_tiles: int = 0
    network_requests: int = 0
    total_request_milliseconds: int = 0
    tile_phase_milliseconds: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def increment(self, field_name: str, amount: int = 1) -> None:
        with self._lock:
            setattr(self, field_name, getattr(self, field_name) + amount)

    def record_download(self, bytes_written: int) -> None:
        with self._lock:
            self.downloaded_tiles += 1
            self.downloaded_bytes += bytes_written

    def record_response(self, status_code: int, elapsed_seconds: float) -> None:
        with self._lock:
            self.network_requests += 1
            self.total_request_milliseconds += int(elapsed_seconds * 1000)
            if status_code == 403:
                self.http_403 += 1
            elif status_code == 429:
                self.http_429 += 1
            elif 500 <= status_code <= 599:
                self.http_5xx += 1

    def record_connection_error(self, elapsed_seconds: float) -> None:
        with self._lock:
            self.connection_errors += 1
            self.network_requests += 1
            self.total_request_milliseconds += int(elapsed_seconds * 1000)

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return {
                "requested_tiles": self.requested_tiles,
                "cache_hits": self.cache_hits,
                "downloaded_tiles": self.downloaded_tiles,
                "downloaded_bytes": self.downloaded_bytes,
                "retries": self.retries,
                "http_403": self.http_403,
                "http_429": self.http_429,
                "http_5xx": self.http_5xx,
                "connection_errors": self.connection_errors,
                "failed_tiles": self.failed_tiles,
                "network_requests": self.network_requests,
                "total_request_milliseconds": self.total_request_milliseconds,
                "tile_phase_milliseconds": self.tile_phase_milliseconds,
            }

    def record_tile_phase(self, elapsed_seconds: float) -> None:
        with self._lock:
            self.tile_phase_milliseconds += int(elapsed_seconds * 1000)


class AdaptiveConcurrencyController:
    """Bounds active tile requests and reacts to recent server responses."""

    SAMPLE_SIZE = 16
    CLEAN_WINDOWS_TO_INCREASE = 4

    def __init__(self, maximum: int, initial: int | None = None, log=None) -> None:
        self.maximum = max(1, int(maximum))
        self.current = min(self.maximum, max(1, int(initial or min(8, self.maximum))))
        self._condition = threading.Condition()
        self._active = 0
        self._sample: deque[bool] = deque(maxlen=self.SAMPLE_SIZE)
        self._clean_windows = 0
        self._log = log or (lambda _message: None)

    def acquire(self) -> None:
        with self._condition:
            while self._active >= self.current:
                self._condition.wait()
            self._active += 1

    def release(self) -> None:
        with self._condition:
            self._active -= 1
            self._condition.notify_all()

    def observe_response(self, status_code: int) -> None:
        self._observe_failure(status_code in (403, 429) or status_code >= 500)

    def observe_tile_result(self, success: bool) -> None:
        """Observe one final tile result, after URL fallback has completed."""
        self._observe_failure(not success)

    def observe_connection_error(self) -> None:
        self._observe_failure(True)

    def _observe_failure(self, failed: bool) -> None:
        with self._condition:
            self._sample.append(failed)
            if len(self._sample) < self.SAMPLE_SIZE:
                return
            failed_responses = sum(self._sample)
            self._sample.clear()
            if failed_responses >= 2:
                previous = self.current
                self.current = max(1, self.current // 2)
                self._clean_windows = 0
                if self.current != previous:
                    self._log(
                        f"Adaptive concurrency reduced {previous} -> {self.current} "
                        f"after {failed_responses}/{self.SAMPLE_SIZE} failed responses."
                    )
                self._condition.notify_all()
                return
            self._clean_windows += 1
            if self._clean_windows >= self.CLEAN_WINDOWS_TO_INCREASE and self.current < self.maximum:
                previous = self.current
                self.current += 1
                self._clean_windows = 0
                self._log(f"Adaptive concurrency increased {previous} -> {self.current} after stable responses.")
                self._condition.notify_all()


def target_zoom(resolution_m: float) -> int:
    if resolution_m <= 0:
        raise ValueError("resolution must be greater than zero")
    zoom = int(math.ceil(math.log(INITIAL_RESOLUTION / resolution_m, 2)))
    return max(0, min(23, zoom))


def lonlat_to_web_mercator(lon: float, lat: float) -> tuple[float, float]:
    lat = max(min(lat, 85.05112878), -85.05112878)
    x = lon * ORIGIN_SHIFT / 180.0
    y = math.log(math.tan((90.0 + lat) * math.pi / 360.0)) / (math.pi / 180.0)
    y = y * ORIGIN_SHIFT / 180.0
    return x, y


def web_mercator_to_lonlat(x: float, y: float) -> tuple[float, float]:
    lon = (x / ORIGIN_SHIFT) * 180.0
    lat = (y / ORIGIN_SHIFT) * 180.0
    lat = 180.0 / math.pi * (2.0 * math.atan(math.exp(lat * math.pi / 180.0)) - math.pi / 2.0)
    return lon, lat


def tile_chunk_bbox(col_min: int, col_max: int, row_min: int, row_max: int, zoom: int) -> list[float]:
    res = INITIAL_RESOLUTION / (2**zoom)
    span = TILE_SIZE * res
    left = -ORIGIN_SHIFT + col_min * span
    right = -ORIGIN_SHIFT + (col_max + 1) * span
    top = ORIGIN_SHIFT - row_min * span
    bottom = ORIGIN_SHIFT - (row_max + 1) * span
    min_lon, min_lat = web_mercator_to_lonlat(left, bottom)
    max_lon, max_lat = web_mercator_to_lonlat(right, top)
    return [min_lon, min_lat, max_lon, max_lat]


def write_world_files(tif_path: Path, left: float, top: float, pixel_size: float, prj_source: Path) -> None:
    tfw_path = tif_path.with_suffix(".tfw")
    tfw_path.write_text(
        "\n".join(
            [
                f"{pixel_size:.12f}",
                "0.0",
                "0.0",
                f"{-pixel_size:.12f}",
                f"{left + pixel_size / 2.0:.12f}",
                f"{top - pixel_size / 2.0:.12f}",
                "",
            ]
        ),
        encoding="utf-8",
    )
    tif_path.with_suffix(".prj").write_text(prj_source.read_text(), encoding="utf-8")


def normalize_proxy_url(proxy_url: str) -> str:
    proxy_url = proxy_url.strip()
    if not proxy_url:
        raise ValueError("proxy URL must not be empty")
    return proxy_url if "://" in proxy_url else f"http://{proxy_url}"


def resolve_proxy_url(proxy_url: str | None = None) -> str | None:
    if proxy_url is not None:
        return normalize_proxy_url(proxy_url)
    proxies = requests.utils.get_environ_proxies(WAYBACK_SERVICE)
    return proxies.get("https") or proxies.get("http")


def describe_proxy(proxy_url: str | None) -> str:
    if proxy_url is None:
        return "direct (no proxy detected)"
    parsed = urlsplit(proxy_url)
    host = parsed.hostname or parsed.netloc
    if parsed.port:
        host = f"{host}:{parsed.port}"
    return urlunsplit((parsed.scheme, host, "", "", ""))


def create_http_session(proxy_url: str | None = None) -> requests.Session:
    session = requests.Session()
    if proxy_url is not None:
        session.trust_env = False
        session.proxies.update({"http": proxy_url, "https": proxy_url})
    adapter = HTTPAdapter(
        pool_connections=SESSION_POOL_SIZE,
        pool_maxsize=SESSION_POOL_SIZE,
        max_retries=0,
    )
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers.update(
        {
            "Connection": "keep-alive",
            "User-Agent": USER_AGENT,
        }
    )
    return session


def get_thread_session(proxy_url: str | None = None) -> requests.Session:
    session = getattr(_thread_local, "session", None)
    if session is None or getattr(_thread_local, "proxy_url", None) != proxy_url:
        clear_thread_session()
        session = create_http_session(proxy_url)
        _thread_local.session = session
        _thread_local.proxy_url = proxy_url
    return session


def clear_thread_session(session: requests.Session | None = None) -> None:
    current = getattr(_thread_local, "session", None)
    if session is None or current is session:
        if current is not None:
            try:
                current.close()
            except Exception:
                pass
        if hasattr(_thread_local, "session"):
            delattr(_thread_local, "session")
        if hasattr(_thread_local, "proxy_url"):
            delattr(_thread_local, "proxy_url")


def probe_wayback(
    *,
    proxy_url: str | None = None,
    timeout: tuple[float, float] = (10.0, 15.0),
    retries: int = 3,
    log=None,
) -> float:
    if retries < 1:
        raise ValueError("probe retries must be at least 1")
    session = create_http_session(proxy_url)
    started = time.monotonic()
    try:
        last_error: Exception | None = None
        for attempt in range(1, retries + 1):
            response = None
            try:
                response = session.get(f"{WAYBACK_SERVICE}?f=json", timeout=timeout)
                status = getattr(response, "status_code", 200)
                if status in (403, 429) or status >= 500:
                    last_error = requests.HTTPError(f"Wayback connectivity probe returned HTTP {status}")
                    if attempt < retries:
                        if log is not None:
                            log(f"Wayback probe received HTTP {status}; retrying probe.")
                        time.sleep(min(2.0, 0.5 * (2 ** (attempt - 1))))
                        continue
                    # An HTTP response proves the host/proxy path is reachable.
                    # Tile downloads have their own URL fallback and retry policy.
                    if log is not None:
                        log(f"Wayback probe received HTTP {status}; continuing with tile-level retries.")
                    return time.monotonic() - started
                response.raise_for_status()
                if not response.headers.get("content-type", "").lower().startswith("application/json"):
                    raise RuntimeError("Wayback connectivity probe did not return JSON metadata.")
                return time.monotonic() - started
            except (requests.ConnectionError, requests.Timeout) as exc:
                last_error = exc
                if attempt < retries:
                    time.sleep(min(2.0, 0.5 * (2 ** (attempt - 1))))
                    continue
                break
            except requests.RequestException as exc:
                raise RuntimeError(f"Wayback connectivity probe failed: {exc}") from exc
            finally:
                if response is not None:
                    response.close()
        raise RuntimeError(f"Wayback connectivity probe failed: {last_error}") from last_error
    finally:
        session.close()


def tile_cache_path(cache_dir: Path, wayback_id: str, zoom: int, row: int, col: int) -> Path:
    return cache_dir / f"r{row:05d}" / f"{wayback_id}_z{zoom}_r{row}_c{col}.jpg"


def tile_request_urls(wayback_id: str, zoom: int, row: int, col: int) -> tuple[str, ...]:
    canonical = f"{WAYBACK_SERVICE}/tile/{wayback_id}/{zoom}/{row}/{col}"
    legacy = f"{WAYBACK_SERVICE}/tile/{zoom}/{row}/{col}?m={wayback_id}"
    return (
        canonical,
        f"{canonical}?m={wayback_id}&blankTile=true",
        f"{legacy}&blankTile=false",
        f"{legacy}&blankTile=true",
    )


def preferred_tile_request_urls(wayback_id: str, zoom: int, row: int, col: int) -> tuple[str, ...]:
    urls = tile_request_urls(wayback_id, zoom, row, col)
    with _url_variant_lock:
        preferred_index = _URL_VARIANT_PREFERENCE.get(wayback_id, 0)
    return urls[preferred_index:] + urls[:preferred_index]


def remember_successful_tile_url(wayback_id: str, url: str, zoom: int, row: int, col: int) -> None:
    variants = tile_request_urls(wayback_id, zoom, row, col)
    try:
        successful_index = variants.index(url)
    except ValueError:
        return
    with _url_variant_lock:
        _URL_VARIANT_PREFERENCE[wayback_id] = successful_index


def download_tile(
    session: requests.Session | None,
    wayback_id: str,
    zoom: int,
    row: int,
    col: int,
    cache_dir: Path,
    retries: int = 5,
    timeout: tuple[float, float] = (10.0, 60.0),
    proxy_url: str | None = None,
    stats: TileDownloadStats | None = None,
    concurrency_controller: AdaptiveConcurrencyController | None = None,
) -> Path:
    if retries < 1:
        raise ValueError("retries must be at least 1")
    if stats is not None:
        stats.increment("requested_tiles")
    cache_dir.mkdir(parents=True, exist_ok=True)
    tile_path = tile_cache_path(cache_dir, wayback_id, zoom, row, col)
    legacy_tile_path = cache_dir / f"{wayback_id}_z{zoom}_r{row}_c{col}.jpg"
    for candidate in [tile_path, legacy_tile_path]:
        if candidate.is_file() and candidate.stat().st_size > 0:
            if stats is not None:
                stats.increment("cache_hits")
            return candidate

    urls = preferred_tile_request_urls(wayback_id, zoom, row, col)
    last_error: Exception | None = None
    active_session = session
    controller_observed = False
    adaptive_failure = False

    def observe_tile_result(success: bool) -> None:
        nonlocal controller_observed
        if concurrency_controller is not None and not controller_observed:
            concurrency_controller.observe_tile_result(success)
            controller_observed = True

    if concurrency_controller is not None:
        concurrency_controller.acquire()
    try:
        for attempt in range(1, retries + 1):
            tile_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = tile_path.with_name(
                f"{tile_path.name}.part.{os.getpid()}.{threading.get_ident()}.{attempt}"
            )
            retry_after = 0.0
            retry_request = False
            try:
                for url in urls:
                    response = None
                    request_started = time.monotonic()
                    try:
                        if active_session is None:
                            active_session = get_thread_session(proxy_url)
                        response = active_session.get(url, timeout=timeout, stream=True)
                        status = getattr(response, "status_code", 200)
                        elapsed = time.monotonic() - request_started
                        if stats is not None:
                            stats.record_response(status, elapsed)
                        if status == 403:
                            adaptive_failure = True
                            last_error = requests.HTTPError(f"403 Forbidden for url: {url}", response=response)
                            try:
                                retry_after = max(retry_after, float(response.headers.get("Retry-After", 0)))
                            except (TypeError, ValueError):
                                pass
                            retry_request = True
                            continue
                        if status == 429 or status >= 500:
                            adaptive_failure = True
                            last_error = requests.HTTPError(f"HTTP {status} for url: {url}", response=response)
                            try:
                                retry_after = max(retry_after, float(response.headers.get("Retry-After", 0)))
                            except (TypeError, ValueError):
                                pass
                            retry_request = True
                            break
                        response.raise_for_status()
                        if not response.headers.get("content-type", "").lower().startswith("image/"):
                            raise RuntimeError(f"Tile request did not return an image: {url}")
                        with tmp_path.open("wb") as handle:
                            for chunk in response.iter_content(TILE_STREAM_CHUNK_SIZE):
                                if chunk:
                                    handle.write(chunk)
                        tmp_path.replace(tile_path)
                        remember_successful_tile_url(wayback_id, url, zoom, row, col)
                        if stats is not None:
                            stats.record_download(tile_path.stat().st_size)
                        observe_tile_result(True)
                        return tile_path
                    except (requests.ConnectionError, requests.Timeout) as exc:
                        elapsed = time.monotonic() - request_started
                        last_error = exc
                        adaptive_failure = True
                        retry_request = True
                        if stats is not None:
                            stats.record_connection_error(elapsed)
                        break
                    except requests.HTTPError as exc:
                        last_error = exc
                        raise
                    finally:
                        if response is not None:
                            response.close()

                if not retry_request and last_error is not None:
                    raise last_error
            except Exception as exc:
                last_error = exc
                retry_request = isinstance(exc, (requests.ConnectionError, requests.Timeout))
                if isinstance(exc, requests.HTTPError):
                    status = getattr(getattr(exc, "response", None), "status_code", None)
                    retry_request = status == 403 or status == 429 or (status is not None and status >= 500)
                    adaptive_failure = adaptive_failure or retry_request
                if not retry_request:
                    raise
            finally:
                try:
                    if tmp_path.exists():
                        tmp_path.unlink()
                except OSError:
                    pass

            if session is None and active_session is not None and retry_request:
                clear_thread_session(active_session)
                active_session = None
            if attempt < retries:
                if stats is not None:
                    stats.increment("retries")
                backoff = min(8.0, 0.5 * (2 ** (attempt - 1)))
                time.sleep(min(30.0, max(backoff, retry_after)))
        if adaptive_failure:
            observe_tile_result(False)
        raise last_error  # type: ignore[misc]
    except Exception:
        if stats is not None:
            stats.increment("failed_tiles")
        raise
    finally:
        if concurrency_controller is not None:
            concurrency_controller.release()


def build_mosaic_chunk(
    *,
    wayback_id: str,
    workers: int,
    work_dir: Path,
    reference_dir: Path | None,
    zoom: int,
    col_min: int,
    col_max: int,
    row_min: int,
    row_max: int,
    output_base: str,
    cache_dir: Path,
    log,
    tile_retries: int = 5,
    tile_timeout: tuple[float, float] = (10.0, 60.0),
    max_in_flight: int | None = None,
    proxy_url: str | None = None,
    stats: TileDownloadStats | None = None,
    adaptive_concurrency: bool = True,
) -> Path:
    cache_dir.mkdir(parents=True, exist_ok=True)
    cols = col_max - col_min + 1
    rows = row_max - row_min + 1
    tile_count = cols * rows
    width = cols * TILE_SIZE
    height = rows * TILE_SIZE
    pixel_size = INITIAL_RESOLUTION / (2**zoom)

    log(f"{output_base}: {tile_count} tiles -> {width} x {height}px")
    raw_dir = work_dir / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    raw_tif = raw_dir / f"{output_base}_raw.tif"

    left = -ORIGIN_SHIFT + col_min * TILE_SIZE * pixel_size
    top = ORIGIN_SHIFT - row_min * TILE_SIZE * pixel_size
    image = Image.new("RGB", (width, height))
    jobs = ((row, col) for row in range(row_min, row_max + 1) for col in range(col_min, col_max + 1))

    stats = stats or TileDownloadStats()
    chunk_stats_before = stats.snapshot()
    completed = 0
    started = time.monotonic()
    worker_count = max(1, int(workers))
    concurrency_controller = (
        AdaptiveConcurrencyController(worker_count, log=log)
        if adaptive_concurrency and worker_count > 1
        else None
    )

    def download_and_decode(position: tuple[int, int]) -> tuple[tuple[int, int], Image.Image]:
        """Fetch one tile and decode it off the main mosaic thread."""
        row, col = position
        tile_path = download_tile(
            None,
            wayback_id,
            zoom,
            row,
            col,
            cache_dir,
            retries=tile_retries,
            timeout=tile_timeout,
            proxy_url=proxy_url,
            stats=stats,
            concurrency_controller=concurrency_controller,
        )
        with Image.open(tile_path) as tile_handle:
            if tile_handle.mode == "RGB":
                tile_handle.load()
                tile = tile_handle.copy()
            else:
                tile = tile_handle.convert("RGB")
        return position, tile

    if worker_count == 1:
        for row, col in jobs:
            (row, col), tile = download_and_decode((row, col))
            try:
                image.paste(tile, ((col - col_min) * TILE_SIZE, (row - row_min) * TILE_SIZE))
            finally:
                tile.close()
            completed += 1
            if completed == tile_count or completed % max(1, min(100, tile_count)) == 0:
                elapsed = max(0.1, time.monotonic() - started)
                log(f"{output_base}: downloaded/mosaicked {completed}/{tile_count} ({completed / elapsed:.1f} tiles/sec)")
    else:
        # Keep only a small window of futures alive. Submitting every tile at once
        # is expensive for large chunks and makes cancellation/retry unwieldy.
        requested_in_flight = max_in_flight or worker_count * 2
        in_flight_limit = max(worker_count, min(tile_count, int(requested_in_flight)))

        def consume(future, position: tuple[int, int]) -> None:
            nonlocal completed
            (row, col), tile = future.result()
            try:
                image.paste(tile, ((col - col_min) * TILE_SIZE, (row - row_min) * TILE_SIZE))
            finally:
                tile.close()
            completed += 1
            if completed == tile_count or completed % max(1, min(100, tile_count)) == 0:
                elapsed = max(0.1, time.monotonic() - started)
                log(
                    f"{output_base}: downloaded/mosaicked {completed}/{tile_count} "
                    f"({completed / elapsed:.1f} tiles/sec)"
                )

        with ThreadPoolExecutor(max_workers=worker_count) as executor:
            pending = {}
            for _ in range(in_flight_limit):
                try:
                    position = next(jobs)
                except StopIteration:
                    break
                pending[executor.submit(download_and_decode, position)] = position

            while pending:
                done, _ = wait(pending, return_when=FIRST_COMPLETED)
                for future in done:
                    position = pending.pop(future)
                    consume(future, position)
                    try:
                        next_position = next(jobs)
                    except StopIteration:
                        continue
                    pending[executor.submit(download_and_decode, next_position)] = next_position

    stats.record_tile_phase(time.monotonic() - started)
    # Raw chunks are short-lived: they are clipped immediately and then deleted.
    # Avoiding LZW here removes a full-image compression pass; final clipped
    # products remain LZW-compressed by the raster engine.
    image.save(raw_tif, compression=None)
    snapshot = stats.snapshot()
    elapsed = max(0.1, time.monotonic() - started)
    chunk_stats = {
        key: snapshot[key] - chunk_stats_before[key]
        for key in snapshot
    }
    log(
        f"{output_base}: tile summary cache_hits={chunk_stats['cache_hits']} "
        f"downloaded={chunk_stats['downloaded_tiles']} ({chunk_stats['downloaded_bytes'] / 1048576:.2f} MiB), "
        f"403={chunk_stats['http_403']} 429={chunk_stats['http_429']} 5xx={chunk_stats['http_5xx']} "
        f"retries={chunk_stats['retries']} failures={chunk_stats['failed_tiles']} "
        f"({tile_count / elapsed:.1f} tiles/sec including mosaic work)"
    )
    prj_source = work_dir / "web_mercator_aux_sphere.prj"
    if not prj_source.exists() and reference_dir is not None:
        prj_source = reference_dir / "web_mercator_aux_sphere.prj"
    write_world_files(raw_tif, left, top, pixel_size, prj_source)
    return raw_tif
