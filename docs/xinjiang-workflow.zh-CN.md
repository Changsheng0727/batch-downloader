# 新疆影像一键流水线

这份文档描述仓库内从行政区边界到最终训练切片的完整流程。仓库不保存影像、缓存或 Shapefile；这些大文件应放在本地数据盘或对象存储中。

## 数据约定

每个来源区域由一组同名文件组成：

```text
新疆_下载/1.shp
新疆_下载/1.shx
新疆_下载/1.dbf
新疆_下载/1.prj
新疆_下载/1.cpg
```

DBF 使用 `dt_adcode` 作为唯一记录 ID，使用 `dt_name` 作为县区名称。一个 Shapefile 可以有多条记录，例如 `1.shp` 会输出天山区、沙依巴克区等多个产品。

## 安装

```powershell
git clone <your-repository-url>
cd batch-downloader
python -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install -U pip
python -m pip install -e .
```

下载和裁剪需要：

- Python 3.10+
- `requests`、`Pillow`、`rasterio`、`shapely`
- ArcGIS Desktop/ArcGIS Pro 的 ArcPy Python（用于读取边界、生成估算和投影几何）
- 能访问 Wayback 的网络或显式 HTTP 代理

## 完整运行

```powershell
imagery-pipeline `
  --boundary-dir E:\postGraduationProject\xinjiang\新疆_下载 `
  --output-root E:\postGraduationProject\xinjiang\xinjiang_products `
  --sources 1,2,3,4,8-9,10-15 `
  --proxy http://127.0.0.1:7900 `
  --workers 12 --max-in-flight 24
```

建议先用 `--dry-run` 检查边界和分块计划，再开始冷缓存下载。`--workers` 和 `--max-in-flight` 不是越大越快；如果 403/429 增加，应降低并发。浏览器式 UA 和自适应并发已经是默认行为。

## 输出与恢复

```text
xinjiang_products/
  tiffs/                       # 完整县区 GeoTIFF
    1_天山区_5m_clipped.tif
  tiles_512/                   # 训练切片
    1_天山区/
      XJ-1_天山区-0-5.png
      tiles_manifest.json
  work/1/                      # 估算 CSV、缓存、状态、临时块
  pipeline_summary.json
```

再次运行同一命令会：

1. 复用 `work/<来源>/tile_cache` 中的已下载瓦片；
2. 跳过已存在且完整的最终 TIFF；
3. 跳过存在清单且至少有一张 PNG 的裁剪目录；
4. 只重做失败或未完成的部分。

`--redo` 会重建 TIFF 和 PNG，只有确认需要重做时才使用。

## 旧文件迁移

旧脚本生成的 `xj_1_r001_5m_clipped.tif` 可以按 DBF 记录顺序迁移为 `1_沙依巴克区_5m_clipped.tif`：

```powershell
imagery-pipeline --phase crop --migrate-legacy `
  --boundary-dir E:\postGraduationProject\xinjiang\新疆_下载 `
  --output-root E:\postGraduationProject\xinjiang\xinjiang_products `
  --tiff-dir E:\postGraduationProject\xinjiang\imagery_xj_last15
```

如果只想改名而不扫描裁剪目录，增加 `--migrate-only`。迁移会跳过已经存在的目标文件。

迁移只在目标文件不存在时执行，并同步移动 `.tfw`、`.prj`、`.aux.xml` 和 `.xml` 伴随文件。

## 速度与质量检查

PNG 阶段默认使用 GDAL 多线程读取、8 个 PNG 编码线程和压缩级别 1。每个区域写出 `tiles_manifest.json`，记录原图尺寸、保留切片数、全黑跳过数和坐标范围。下载阶段的状态 CSV 和日志记录缓存命中、下载字节数、HTTP 状态、重试和失败瓦片。

提交 GitHub 前请确认：

- `git status` 中没有 TIFF/PNG/缓存/边界数据；
- `python -m pytest -q` 通过；
- 用一个小来源运行 `--dry-run`，再运行实际任务；
- `pipeline_summary.json` 与 `download_status_*.csv` 已保存到本地运行目录而不是仓库。
