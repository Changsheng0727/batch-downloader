use std::collections::HashSet;
use std::env;
use std::fmt::{Display, Formatter};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use anyhow::{anyhow, bail, Context, Result};
use futures_util::stream::{self, StreamExt};
use reqwest::header::{HeaderMap, CONTENT_TYPE, RETRY_AFTER};
use reqwest::Client;
use serde::{Deserialize, Serialize};
use tokio::io::AsyncWriteExt;
use tokio::time::sleep;

pub const WAYBACK_SERVICE: &str =
    "https://wayback.maptiles.arcgis.com/arcgis/rest/services/World_Imagery/MapServer";
pub const DEFAULT_USER_AGENT: &str = concat!(
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) ",
    "AppleWebKit/537.36 (KHTML, like Gecko) ",
    "Chrome/131.0.0.0 Safari/537.36",
);

#[derive(Clone, Debug)]
pub struct DownloaderConfig {
    pub wayback_id: String,
    pub cache_directory: PathBuf,
    pub concurrency: usize,
    pub retries: u32,
    pub connect_timeout: Duration,
    pub read_timeout: Duration,
    pub user_agent: String,
    pub proxy_url: Option<String>,
}

impl DownloaderConfig {
    pub fn validate(&self) -> Result<()> {
        if self.concurrency == 0 {
            bail!("concurrency must be at least 1");
        }
        if self.retries == 0 {
            bail!("retries must be at least 1");
        }
        if self.connect_timeout.is_zero() || self.read_timeout.is_zero() {
            bail!("timeouts must be greater than zero");
        }
        if self.wayback_id.trim().is_empty() {
            bail!("wayback_id must not be empty");
        }
        Ok(())
    }
}

#[derive(Clone)]
pub struct TileDownloader {
    client: Client,
    config: Arc<DownloaderConfig>,
    temporary_file_sequence: Arc<AtomicU64>,
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum TileStatus {
    Cached,
    Downloaded { bytes: u64 },
}

#[derive(Debug)]
pub struct TileFailure {
    pub row: u32,
    pub column: u32,
    pub error: anyhow::Error,
}

#[derive(Debug, Default, Serialize)]
pub struct DownloadSummary {
    pub requested_tiles: u64,
    pub downloaded_tiles: u64,
    pub cached_tiles: u64,
    pub failed_tiles: u64,
    pub downloaded_bytes: u64,
    pub elapsed_seconds: f64,
    pub tiles_per_second: f64,
    pub mebibytes_per_second: f64,
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct TileRange {
    pub column_min: u32,
    pub column_max: u32,
    pub row_min: u32,
    pub row_max: u32,
}

impl TileRange {
    pub fn tile_count(&self) -> u64 {
        if self.column_min > self.column_max || self.row_min > self.row_max {
            return 0;
        }
        let column_count = u64::from(self.column_max) - u64::from(self.column_min) + 1;
        let row_count = u64::from(self.row_max) - u64::from(self.row_min) + 1;
        column_count * row_count
    }

    pub fn coordinates(self) -> impl Iterator<Item = (u32, u32)> {
        (self.row_min..=self.row_max).flat_map(move |row| {
            (self.column_min..=self.column_max).map(move |column| (row, column))
        })
    }
}

#[derive(Debug, Deserialize)]
pub struct EstimateRow {
    pub id: u32,
    pub col_min: u32,
    pub col_max: u32,
    pub row_min: u32,
    pub row_max: u32,
}

impl EstimateRow {
    pub fn tile_range(&self) -> TileRange {
        TileRange {
            column_min: self.col_min,
            column_max: self.col_max,
            row_min: self.row_min,
            row_max: self.row_max,
        }
    }

    pub fn validate(&self) -> Result<()> {
        if self.col_min > self.col_max || self.row_min > self.row_max {
            bail!("area {} has invalid tile bounds", self.id);
        }
        Ok(())
    }
}

#[derive(Debug)]
struct HttpFailure {
    status_code: u16,
    retry_after: Option<Duration>,
    message: String,
}

impl Display for HttpFailure {
    fn fmt(&self, formatter: &mut Formatter<'_>) -> std::fmt::Result {
        self.message.fmt(formatter)
    }
}

impl std::error::Error for HttpFailure {}

impl TileDownloader {
    pub fn new(config: DownloaderConfig) -> Result<Self> {
        config.validate()?;
        let proxy_url = config.proxy_url.clone().or_else(detect_system_proxy);
        let mut client_builder = Client::builder()
            .user_agent(config.user_agent.clone())
            .connect_timeout(config.connect_timeout)
            .timeout(config.read_timeout)
            .pool_max_idle_per_host(config.concurrency)
            .pool_idle_timeout(Duration::from_secs(90))
            .tcp_keepalive(Duration::from_secs(30))
            // Wayback's proxy path is more reliable with the HTTP/1.1
            // behavior used by the existing Python requests client.
            .http1_only();
        if let Some(proxy_url) = proxy_url.as_deref() {
            client_builder = client_builder.proxy(
                reqwest::Proxy::all(proxy_url)
                    .with_context(|| format!("invalid proxy URL: {proxy_url}"))?,
            );
            println!("using proxy: {proxy_url}");
        }
        let client = client_builder
            .build()
            .context("failed to build the HTTP client")?;
        Ok(Self {
            client,
            config: Arc::new(config),
            temporary_file_sequence: Arc::new(AtomicU64::new(0)),
        })
    }

    pub fn cache_path(&self, zoom: u8, row: u32, column: u32) -> PathBuf {
        self.config
            .cache_directory
            .join(format!("r{row:05}"))
            .join(format!(
                "{}_z{zoom}_r{row}_c{column}.jpg",
                self.config.wayback_id
            ))
    }

    pub async fn download_tile(&self, zoom: u8, row: u32, column: u32) -> Result<TileStatus> {
        let tile_path = self.cache_path(zoom, row, column);
        if is_non_empty_file(&tile_path).await {
            return Ok(TileStatus::Cached);
        }

        if self.config.retries == 0 {
            bail!("retries must be at least 1");
        }
        if let Some(parent_directory) = tile_path.parent() {
            tokio::fs::create_dir_all(parent_directory)
                .await
                .with_context(|| format!("failed to create {}", parent_directory.display()))?;
        }

        let mut last_error: Option<anyhow::Error> = None;
        for attempt_number in 1..=self.config.retries {
            let mut retry_after = Duration::ZERO;
            let mut should_retry = false;

            for request_url in tile_request_urls(&self.config.wayback_id, zoom, row, column) {
                match self
                    .download_from_url(&request_url, &tile_path, row, column)
                    .await
                {
                    Ok(downloaded_bytes) => {
                        return Ok(TileStatus::Downloaded {
                            bytes: downloaded_bytes,
                        });
                    }
                    Err(error) => {
                        if let Some(http_failure) = error.downcast_ref::<HttpFailure>() {
                            if http_failure.status_code == 403 {
                                retry_after =
                                    retry_after.max(http_failure.retry_after.unwrap_or_default());
                                last_error = Some(anyhow!(http_failure.message.clone()));
                                should_retry = true;
                                continue;
                            }
                            if http_failure.status_code == 429 || http_failure.status_code >= 500 {
                                retry_after =
                                    retry_after.max(http_failure.retry_after.unwrap_or_default());
                                last_error = Some(anyhow!(http_failure.message.clone()));
                                should_retry = true;
                                break;
                            }
                        }
                        if error.downcast_ref::<reqwest::Error>().is_some() {
                            last_error = Some(error);
                            should_retry = true;
                            break;
                        }
                        return Err(error);
                    }
                }
            }

            if !should_retry {
                break;
            }
            if attempt_number < self.config.retries {
                let backoff = exponential_backoff(attempt_number, retry_after);
                sleep(backoff).await;
            }
        }

        Err(last_error.unwrap_or_else(|| anyhow!("tile request failed without an error")))
    }

    async fn download_from_url(
        &self,
        request_url: &str,
        tile_path: &Path,
        row: u32,
        column: u32,
    ) -> Result<u64> {
        let response = self.client.get(request_url).send().await;
        let response = match response {
            Ok(response) => response,
            Err(error) => return Err(error.into()),
        };
        let status_code = response.status().as_u16();
        if !response.status().is_success() {
            let retry_after = parse_retry_after(response.headers());
            return Err(anyhow!(HttpFailure {
                status_code,
                retry_after,
                message: format!(
                    "HTTP {status_code} for tile row={row}, column={column}: {request_url}"
                ),
            }));
        }

        let content_type = response
            .headers()
            .get(CONTENT_TYPE)
            .and_then(|header_value| header_value.to_str().ok())
            .unwrap_or_default();
        if !content_type.to_ascii_lowercase().starts_with("image/") {
            bail!("tile response was not an image ({content_type}) for {request_url}");
        }

        let temporary_path = self.temporary_path(tile_path);
        let bytes_written = async {
            let mut temporary_file = tokio::fs::File::create(&temporary_path)
                .await
                .with_context(|| format!("failed to create {}", temporary_path.display()))?;
            let mut response_stream = response;
            let mut bytes_written = 0_u64;
            while let Some(chunk) = response_stream.chunk().await? {
                temporary_file.write_all(&chunk).await?;
                bytes_written += chunk.len() as u64;
            }
            temporary_file.flush().await?;
            Ok::<u64, anyhow::Error>(bytes_written)
        }
        .await;

        let bytes_written = match bytes_written {
            Ok(bytes_written) => bytes_written,
            Err(error) => {
                remove_file_if_present(&temporary_path).await;
                return Err(error);
            }
        };
        if bytes_written == 0 {
            remove_file_if_present(&temporary_path).await;
            bail!("tile response was empty for {request_url}");
        }

        if is_non_empty_file(tile_path).await {
            remove_file_if_present(&temporary_path).await;
            return Ok(bytes_written);
        }
        if let Err(error) = tokio::fs::rename(&temporary_path, tile_path).await {
            if is_non_empty_file(tile_path).await {
                remove_file_if_present(&temporary_path).await;
                return Ok(bytes_written);
            }
            remove_file_if_present(&temporary_path).await;
            return Err(error).with_context(|| format!("failed to commit {}", tile_path.display()));
        }
        Ok(bytes_written)
    }

    fn temporary_path(&self, tile_path: &Path) -> PathBuf {
        let sequence_number = self.temporary_file_sequence.fetch_add(1, Ordering::Relaxed);
        let process_id = std::process::id();
        tile_path.with_file_name(format!(
            "{}.part.{process_id}.{sequence_number}",
            tile_path.file_name().unwrap_or_default().to_string_lossy()
        ))
    }
}

pub async fn download_ranges(
    downloader: Arc<TileDownloader>,
    zoom: u8,
    ranges: impl IntoIterator<Item = TileRange>,
) -> Result<DownloadSummary> {
    let ranges: Vec<TileRange> = ranges.into_iter().collect();
    for tile_range in &ranges {
        if tile_range.column_min > tile_range.column_max || tile_range.row_min > tile_range.row_max
        {
            bail!("tile range minimums must not exceed maximums");
        }
    }
    let requested_range_tiles: u64 = ranges.iter().map(TileRange::tile_count).sum();
    let unique_coordinate_capacity = usize::try_from(requested_range_tiles).unwrap_or(usize::MAX);
    let mut unique_coordinates = HashSet::with_capacity(unique_coordinate_capacity);
    for tile_range in ranges {
        unique_coordinates.extend(tile_range.coordinates());
    }
    let coordinates = unique_coordinates.into_iter();
    let requested_tiles = coordinates.size_hint().0 as u64;
    let started_at = Instant::now();
    let mut summary = DownloadSummary {
        requested_tiles,
        ..DownloadSummary::default()
    };
    let mut failures: Vec<TileFailure> = Vec::new();

    let tile_results = stream::iter(coordinates.map(|(row, column)| {
        let downloader = Arc::clone(&downloader);
        async move {
            let result = downloader.download_tile(zoom, row, column).await;
            (row, column, result)
        }
    }))
    .buffer_unordered(downloader.config.concurrency);
    tokio::pin!(tile_results);

    while let Some((row, column, result)) = tile_results.next().await {
        match result {
            Ok(TileStatus::Cached) => summary.cached_tiles += 1,
            Ok(TileStatus::Downloaded { bytes }) => {
                summary.downloaded_tiles += 1;
                summary.downloaded_bytes += bytes;
            }
            Err(error) => failures.push(TileFailure { row, column, error }),
        }
        let completed_tiles =
            summary.cached_tiles + summary.downloaded_tiles + failures.len() as u64;
        if completed_tiles.is_multiple_of(100) || completed_tiles == summary.requested_tiles {
            let elapsed_seconds = started_at.elapsed().as_secs_f64().max(0.001);
            println!(
                "progress: {completed_tiles}/{} tiles, {:.1} tiles/sec, {:.2} MiB downloaded",
                summary.requested_tiles,
                completed_tiles as f64 / elapsed_seconds,
                summary.downloaded_bytes as f64 / 1_048_576.0
            );
        }
    }

    summary.failed_tiles = failures.len() as u64;
    summary.elapsed_seconds = started_at.elapsed().as_secs_f64();
    summary.tiles_per_second = summary.requested_tiles as f64 / summary.elapsed_seconds.max(0.001);
    summary.mebibytes_per_second =
        summary.downloaded_bytes as f64 / 1_048_576.0 / summary.elapsed_seconds.max(0.001);

    if let Some(first_failure) = failures.into_iter().next() {
        bail!(
            "{} tile(s) failed; first failure row={}, column={}: {}",
            summary.failed_tiles,
            first_failure.row,
            first_failure.column,
            first_failure.error
        );
    }
    Ok(summary)
}

pub fn load_estimate_rows(
    path: &Path,
    selected_area_ids: Option<&[u32]>,
) -> Result<Vec<EstimateRow>> {
    let csv_contents = std::fs::read(path)
        .with_context(|| format!("failed to open estimate CSV {}", path.display()))?;
    let csv_contents = csv_contents
        .strip_prefix(&[0xEF, 0xBB, 0xBF])
        .unwrap_or(&csv_contents);
    let mut reader = csv::ReaderBuilder::new()
        .flexible(true)
        .from_reader(csv_contents);
    let mut rows = Vec::new();
    for record in reader.deserialize() {
        let row: EstimateRow =
            record.with_context(|| format!("invalid estimate row in {}", path.display()))?;
        row.validate()?;
        if selected_area_ids.is_none_or(|ids| ids.contains(&row.id)) {
            rows.push(row);
        }
    }
    if rows.is_empty() {
        bail!("estimate CSV contains no selected areas");
    }
    Ok(rows)
}

pub fn parse_area_selection(selection: Option<&str>) -> Result<Option<Vec<u32>>> {
    let Some(selection) = selection else {
        return Ok(None);
    };
    let mut area_ids = Vec::new();
    for part in selection
        .split(',')
        .map(str::trim)
        .filter(|part| !part.is_empty())
    {
        if let Some((start_text, end_text)) = part.split_once('-') {
            let start: u32 = start_text
                .trim()
                .parse()
                .with_context(|| format!("invalid area: {part}"))?;
            let end: u32 = end_text
                .trim()
                .parse()
                .with_context(|| format!("invalid area: {part}"))?;
            if start > end {
                bail!("area range must be ascending: {part}");
            }
            area_ids.extend(start..=end);
        } else {
            area_ids.push(
                part.parse()
                    .with_context(|| format!("invalid area: {part}"))?,
            );
        }
    }
    area_ids.sort_unstable();
    area_ids.dedup();
    if area_ids.is_empty() {
        bail!("area selection is empty");
    }
    Ok(Some(area_ids))
}

pub fn tile_request_urls(wayback_id: &str, zoom: u8, row: u32, column: u32) -> [String; 4] {
    let canonical = format!("{WAYBACK_SERVICE}/tile/{wayback_id}/{zoom}/{row}/{column}");
    let legacy = format!("{WAYBACK_SERVICE}/tile/{zoom}/{row}/{column}?m={wayback_id}");
    [
        canonical.clone(),
        format!("{canonical}?m={wayback_id}&blankTile=true"),
        format!("{legacy}&blankTile=false"),
        format!("{legacy}&blankTile=true"),
    ]
}

fn exponential_backoff(attempt_number: u32, retry_after: Duration) -> Duration {
    let base_seconds = 0.5_f64 * 2_f64.powi((attempt_number - 1) as i32);
    let capped_seconds = base_seconds.min(8.0);
    let jitter_millis = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|duration| u64::from(duration.subsec_millis()) % 250)
        .unwrap_or(0);
    retry_after.max(Duration::from_millis(
        (capped_seconds * 1000.0) as u64 + jitter_millis,
    ))
}

fn parse_retry_after(headers: &HeaderMap) -> Option<Duration> {
    headers
        .get(RETRY_AFTER)
        .and_then(|value| value.to_str().ok())
        .and_then(|value| value.trim().parse::<u64>().ok())
        .map(Duration::from_secs)
}

fn detect_system_proxy() -> Option<String> {
    for variable_name in [
        "HTTPS_PROXY",
        "https_proxy",
        "HTTP_PROXY",
        "http_proxy",
        "ALL_PROXY",
        "all_proxy",
    ] {
        if let Ok(proxy_url) = env::var(variable_name) {
            let proxy_url = proxy_url.trim();
            if !proxy_url.is_empty() {
                return Some(normalize_proxy_url(proxy_url));
            }
        }
    }
    detect_windows_proxy()
}

fn normalize_proxy_url(proxy_url: &str) -> String {
    if proxy_url.contains("://") {
        proxy_url.to_owned()
    } else {
        format!("http://{proxy_url}")
    }
}

#[cfg(windows)]
fn detect_windows_proxy() -> Option<String> {
    use winreg::enums::HKEY_CURRENT_USER;
    use winreg::RegKey;

    let internet_settings = RegKey::predef(HKEY_CURRENT_USER)
        .open_subkey("Software\\Microsoft\\Windows\\CurrentVersion\\Internet Settings")
        .ok()?;
    let proxy_enabled: u32 = internet_settings.get_value("ProxyEnable").ok()?;
    if proxy_enabled == 0 {
        return None;
    }
    let proxy_server: String = internet_settings.get_value("ProxyServer").ok()?;
    let proxy_server = proxy_server.trim();
    if proxy_server.is_empty() {
        return None;
    }
    let proxy_server = proxy_server
        .split(';')
        .find_map(|entry| {
            entry
                .strip_prefix("https=")
                .or_else(|| entry.strip_prefix("http="))
        })
        .unwrap_or(proxy_server)
        .trim();
    Some(normalize_proxy_url(proxy_server))
}

#[cfg(not(windows))]
fn detect_windows_proxy() -> Option<String> {
    None
}

async fn is_non_empty_file(path: &Path) -> bool {
    tokio::fs::metadata(path)
        .await
        .map(|metadata| metadata.is_file() && metadata.len() > 0)
        .unwrap_or(false)
}

async fn remove_file_if_present(path: &Path) {
    let _ = tokio::fs::remove_file(path).await;
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_area_ranges_and_removes_duplicates() {
        assert_eq!(
            parse_area_selection(Some("3, 1-3, 8")).unwrap(),
            Some(vec![1, 2, 3, 8])
        );
    }

    #[test]
    fn rejects_descending_area_ranges() {
        assert!(parse_area_selection(Some("8-3")).is_err());
    }

    #[test]
    fn counts_tile_range_coordinates() {
        let tile_range = TileRange {
            column_min: 10,
            column_max: 12,
            row_min: 20,
            row_max: 21,
        };
        assert_eq!(tile_range.tile_count(), 6);
        assert_eq!(tile_range.coordinates().count(), 6);
    }

    #[test]
    fn preserves_python_cache_layout_and_fallback_urls() {
        let config = DownloaderConfig {
            wayback_id: "58924".to_owned(),
            cache_directory: PathBuf::from("cache"),
            concurrency: 8,
            retries: 5,
            connect_timeout: Duration::from_secs(10),
            read_timeout: Duration::from_secs(60),
            user_agent: "test".to_owned(),
            proxy_url: None,
        };
        let downloader = TileDownloader::new(config).unwrap();
        assert_eq!(
            downloader.cache_path(15, 11937, 24352),
            PathBuf::from("cache/r11937/58924_z15_r11937_c24352.jpg")
        );
        let urls = tile_request_urls("58924", 15, 11937, 24352);
        assert_eq!(urls.len(), 4);
        assert!(urls[0].contains("/tile/58924/15/11937/24352"));
        assert!(urls[2].contains("?m=58924&blankTile=false"));
    }
}
