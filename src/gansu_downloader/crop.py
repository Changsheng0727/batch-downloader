import json
import math
import os
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

import numpy as np
import rasterio
from PIL import Image


def ensure_dir(folder):
    if not os.path.exists(folder):
        os.makedirs(folder)


def clear_old_results(folder):
    """
    清空旧的 PNG 切片和 tiles_manifest.json，
    防止以前城市的结果混在一起。
    """
    if not os.path.exists(folder):
        return

    for name in os.listdir(folder):
        path = os.path.join(folder, name)
        if os.path.isfile(path):
            if name.lower().endswith(".png") or name == "tiles_manifest.json":
                os.remove(path)


def is_all_black(tile_array):
    """
    判断一个切片是否全黑。

    tile_array:
        单波段: (H, W)
        多波段: (C, H, W)
    """
    return not tile_array.any()


def save_png(tile_array, save_path, compress_level=3):
    """
    保存为 PNG。

    支持：
    - 单波段灰度
    - 3 波段 RGB
    - 4 波段 RGBA
    """
    if tile_array.ndim == 2:
        img = Image.fromarray(tile_array)
    elif tile_array.ndim == 3:
        tile_array = np.transpose(tile_array, (1, 2, 0))
        if tile_array.shape[2] == 1:
            img = Image.fromarray(tile_array[:, :, 0])
        elif tile_array.shape[2] == 3:
            img = Image.fromarray(tile_array, mode="RGB")
        elif tile_array.shape[2] == 4:
            img = Image.fromarray(tile_array, mode="RGBA")
        else:
            raise ValueError(
                f"不支持的波段数: {tile_array.shape[2]}，仅支持 1/3/4 波段"
            )
    else:
        raise ValueError("tile_array 维度不正确")

    save_kwargs = {}
    if save_path.lower().endswith(".png"):
        save_kwargs["compress_level"] = compress_level
    img.save(save_path, **save_kwargs)


def _save_png_job(tile_array, save_path, compress_level):
    """Worker entry point for bounded parallel PNG encoding."""
    save_png(tile_array, save_path, compress_level=compress_level)


def append_tile_range(saved_tile_ranges, row, col):
    if saved_tile_ranges and saved_tile_ranges[-1]["row"] == row:
        col_ranges = saved_tile_ranges[-1]["col_ranges"]
        if col_ranges[-1][1] + 1 == col:
            col_ranges[-1][1] = col
        else:
            col_ranges.append([col, col])
        return

    saved_tile_ranges.append({
        "row": row,
        "col_ranges": [[col, col]],
    })


def compute_strip_width(width, tile_size, band_count, dtype, strip_byte_limit_mb):
    limit_bytes = max(1, int(strip_byte_limit_mb * 1024 * 1024))
    bytes_per_value = np.dtype(dtype).itemsize
    bytes_per_pixel_row = max(1, band_count * tile_size * bytes_per_value)
    max_width = limit_bytes // bytes_per_pixel_row
    if max_width < tile_size:
        max_width = tile_size
    strip_width = (max_width // tile_size) * tile_size
    if strip_width < tile_size:
        strip_width = tile_size
    return min(width, strip_width)


def split_tiff_to_png(
    input_tiff,
    output_folder,
    province_name,
    city_name,
    tile_size=512,
    clear_old_png=True,
    manifest_mode="compact",
    progress_every=200,
    verbose_tiles=False,
    strip_byte_limit_mb=256,
    gdal_num_threads="ALL_CPUS",
    png_compress_level=1,
    png_workers=8,
    max_pending_png=None,
):
    """
    将 TIFF 切割成若干 PNG 小图，并去掉全黑块。

    命名格式：
        省份-城市-行号-列号.png

    例如：
        HeBei-BaoDing-0-0.png
        HeBei-BaoDing-0-1.png

    manifest_mode:
        - "compact": 仅保存每行的列范围，适合大批量任务
        - "full": 保存每张切片的 filename/row/col 详情

    gdal_num_threads:
        传给 GDAL GeoTIFF 读取器的解码线程数。默认使用所有 CPU 线程；
        传入 None 或空字符串可关闭该选项。
    """
    if manifest_mode not in {"compact", "full"}:
        raise ValueError("manifest_mode 仅支持 'compact' 或 'full'")
    if strip_byte_limit_mb <= 0:
        raise ValueError("strip_byte_limit_mb 必须大于 0")
    if not 0 <= int(png_compress_level) <= 9:
        raise ValueError("png_compress_level 必须在 0 到 9 之间")
    png_workers = max(1, int(png_workers))
    if max_pending_png is None:
        max_pending_png = png_workers * 2
    max_pending_png = max(png_workers, int(max_pending_png))

    ensure_dir(output_folder)

    if clear_old_png:
        clear_old_results(output_folder)
        print(f"已清空旧结果: {output_folder}")

    print("当前裁剪区域信息：")
    print(f"省份命名: {province_name}")
    print(f"城市命名: {city_name}")
    print(f"输入影像: {input_tiff}")
    print(f"输出路径: {output_folder}")

    open_kwargs = {}
    if gdal_num_threads:
        open_kwargs["NUM_THREADS"] = str(gdal_num_threads)

    with rasterio.open(input_tiff, **open_kwargs) as src:
        width = src.width
        height = src.height
        count = src.count
        dtype = src.dtypes[0]
        crs = src.crs.to_string() if src.crs else None
        transform = list(src.transform)
        nodata = src.nodata

        print(f"\n原图尺寸: width={width}, height={height}, bands={count}, dtype={dtype}")

        n_rows = math.ceil(height / tile_size)
        n_cols = math.ceil(width / tile_size)
        total_tiles = n_rows * n_cols
        strip_width = compute_strip_width(width, tile_size, count, dtype, strip_byte_limit_mb)

        saved_tiles = [] if manifest_mode == "full" else None
        saved_tile_ranges = [] if manifest_mode == "compact" else None
        saved_tile_count = 0
        removed_black_count = 0
        processed_tiles = 0
        started = time.time()

        def finish_ready(futures, wait_for_all=False):
            if not futures:
                return
            if wait_for_all:
                done, _ = wait(futures)
            else:
                done, _ = wait(futures, return_when=FIRST_COMPLETED)
            for future in done:
                future.result()
                futures.remove(future)

        png_executor = ThreadPoolExecutor(max_workers=png_workers) if png_workers > 1 else None
        pending_png = []

        try:
            for row in range(n_rows):
                y0 = row * tile_size
                y1 = min(y0 + tile_size, height)
                row_height = y1 - y0

                for strip_x0 in range(0, width, strip_width):
                    strip_x1 = min(strip_x0 + strip_width, width)
                    strip_window = rasterio.windows.Window(
                        col_off=strip_x0,
                        row_off=y0,
                        width=strip_x1 - strip_x0,
                        height=row_height,
                    )
                    strip_data = src.read(window=strip_window)

                    start_col = strip_x0 // tile_size
                    end_col = int(math.ceil(float(strip_x1) / tile_size))
                    for col in range(start_col, end_col):
                        x0 = col * tile_size
                        x1 = min(x0 + tile_size, width)
                        local_x0 = x0 - strip_x0
                        local_x1 = local_x0 + (x1 - x0)
                        tile_data = strip_data[:, :, local_x0:local_x1]
                        needs_padding = (row_height != tile_size) or (x1 - x0 != tile_size)

                        if count == 1:
                            tile_band = tile_data[0]
                            if needs_padding:
                                tile_array = np.zeros((tile_size, tile_size), dtype=tile_band.dtype)
                                tile_array[:tile_band.shape[0], :tile_band.shape[1]] = tile_band
                            else:
                                tile_array = tile_band
                        else:
                            if needs_padding:
                                tile_array = np.zeros((count, tile_size, tile_size), dtype=tile_data.dtype)
                                tile_array[:, :tile_data.shape[1], :tile_data.shape[2]] = tile_data
                            else:
                                tile_array = tile_data

                        processed_tiles += 1

                        if is_all_black(tile_array):
                            removed_black_count += 1
                        else:
                            filename = f"{province_name}-{city_name}-{row}-{col}.png"
                            save_path = os.path.join(output_folder, filename)
                            # Copy only the selected tile so queued jobs do not retain
                            # the complete strip-sized NumPy buffer.
                            tile_array = np.ascontiguousarray(tile_array)
                            if png_executor is None:
                                save_png(tile_array, save_path, compress_level=int(png_compress_level))
                            else:
                                pending_png.append(
                                    png_executor.submit(
                                        _save_png_job,
                                        tile_array,
                                        save_path,
                                        int(png_compress_level),
                                    )
                                )
                                if len(pending_png) >= max_pending_png:
                                    finish_ready(pending_png)
                            saved_tile_count += 1

                            if manifest_mode == "full":
                                saved_tiles.append({
                                    "filename": filename,
                                    "row": row,
                                    "col": col,
                                })
                            else:
                                append_tile_range(saved_tile_ranges, row, col)

                            if verbose_tiles:
                                print(f"已保存: {filename}")

                        if (not verbose_tiles) and progress_every > 0:
                            if processed_tiles == total_tiles or processed_tiles % progress_every == 0:
                                elapsed = max(0.1, time.time() - started)
                                print(
                                    f"处理进度: {processed_tiles}/{total_tiles}, "
                                    f"保留={saved_tile_count}, 全黑跳过={removed_black_count}, "
                                    f"{processed_tiles / elapsed:.1f} tiles/sec"
                                )
            finish_ready(pending_png, wait_for_all=True)
        finally:
            if png_executor is not None:
                png_executor.shutdown(wait=True)

        manifest = {
            "source_tiff": os.path.abspath(input_tiff),
            "province_name": province_name,
            "city_name": city_name,
            "tile_size": tile_size,
            "original_width": width,
            "original_height": height,
            "bands": count,
            "dtype": dtype,
            "crs": crs,
            "transform": transform,
            "nodata": nodata,
            "n_rows": n_rows,
            "n_cols": n_cols,
            "manifest_mode": manifest_mode,
            "saved_tile_count": saved_tile_count,
            "removed_black_tile_count": removed_black_count,
        }
        if manifest_mode == "full":
            manifest["saved_tiles"] = saved_tiles
        else:
            manifest["saved_tile_ranges"] = saved_tile_ranges

        manifest_path = os.path.join(output_folder, "tiles_manifest.json")
        with open(manifest_path, "w", encoding="utf-8") as f:
            json.dump(manifest, f, ensure_ascii=False, indent=2)

        print("\n切割完成")
        print(f"总行数: {n_rows}, 总列数: {n_cols}")
        print(f"保留切片数: {saved_tile_count}")
        print(f"删除全黑切片数: {removed_black_count}")
        print(f"清单文件已保存: {manifest_path}")

