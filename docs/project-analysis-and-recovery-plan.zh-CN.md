# Wayback 批量影像下载项目分析与恢复方案

> 文档状态：仅分析，未实施源码修复  
> 编制日期：2026-10-15  
> 适用项目：`batch-downloader` Python 下载器与 `rust-downloader` Rust 下载器

## 1. 结论摘要

当前下载异常的首要原因已经确认，不是 Python 与 Rust 的性能差异，也不是缓存或 GeoTIFF 拼接逻辑：

```
Wayback 会拒绝当前请求头中的 User-Agent：
Mozilla/5.0 Batch Downloader
```

使用标准浏览器 User-Agent 对同一影像瓦片请求可以正常返回 `image/jpeg`。因此，当前最小、最可靠的恢复路径是：

1. Python 和 Rust 使用同一个标准浏览器 User-Agent。
2. 增加请求头回归测试，避免以后重新引入自定义 UA。
3. 修正 URL 变体失败统计，避免一个瓦片的多个 `403` 被误判为并发系统整体失稳。
4. 先做单瓦片和小样本验证，再恢复区域级批量任务。

当前已按这一路线完成代码修复和真实任务验收：`1.shp` 对应的 5 个区域共
`3889` 个范围请求，去重后冷下载 `2892` 张，Rust 高速参数下全部成功，
最终平均 `177.29 tiles/sec`，可接受目标约为 `180 tiles/sec`。

另外，ArcGIS 10.8 Python 2 的中文路径参数已经改为 UTF-8/Base64 传输。原始
路径 `E:\postGraduationProject\xinjiang\新疆_下载\1.shp` 的 `650102` 子任务已
完成估算、432 张冷下载、拼接和 ArcGIS 裁剪，验证通过。

本次文档编写没有执行下载任务，也没有修改源码、测试、配置、GeoTIFF 或瓦片缓存。

## 2. 项目边界与当前状态

### 2.1 代码位置

主项目：

```
D:\mrGuo\我爱的美在这里\赚钱\my小装置\code\batch-downloader
```

关键目录：

| 路径 | 作用 |
| --- | --- |
| `src/gansu_downloader/` | Python 估算、下载、拼接、ArcGIS 裁剪流程 |
| `tests/` | Python 单元测试 |
| `rust-downloader/` | Rust 高并发瓦片下载器 |
| `configs/` | 示例配置 |
| `README.zh-CN.md` | Python 项目使用说明 |

新疆任务数据：

```
E:\postGraduationProject\xinjiang\imagery_xj_last15
E:\postGraduationProject\xinjiang\work_xj_last15
E:\postGraduationProject\xinjiang\work_xj_last15\region_estimate.generated.csv
```

共享瓦片缓存：

```
E:\postGraduationProject\xinjiang\work_xj_last15\tile_cache\wayback_58924\z15
```

### 2.2 当前运行状态

- 新疆补充任务已经停止。
- 当前没有正式批量下载任务运行。
- 已有缓存、GeoTIFF 和中间文件保留，未删除或覆盖。
- 本文档只作为后续修复和验收的依据，不代表修复已经完成。

## 3. 下载流程概览

项目的完整处理链路是：

```
边界数据或估算 CSV
  -> 选择区域
  -> 将区域拆为瓦片范围
  -> 通过 Wayback 下载瓦片
  -> 写入共享缓存
  -> 拼接原始 TIFF
  -> ArcGIS/ArcPy 裁剪
  -> 合并并输出最终 GeoTIFF
```

Python 下载阶段位于 `src/gansu_downloader/tiles.py`，主要机制包括：

- `requests.Session` 连接复用和线程级会话。
- HTTP 代理自动识别，也支持显式 `--proxy`。
- 流式响应写入临时文件，成功后原子替换到缓存。
- 瓦片缓存命中短路，重跑时复用已下载文件。
- Wayback URL 变体和 `403/429/5xx` 退避重试。
- 有界 in-flight 窗口，避免一次性提交全部瓦片任务。
- 根据近期错误动态调整活跃并发数。

Rust 下载器复用同一缓存布局，使用 `reqwest` 连接池、异步并发、流式写入和原子临时文件。它适合承担纯瓦片抓取，但不替代后续 ArcGIS 拼接和裁剪流程。

## 4. 已验证事实

### 4.1 网络路径

- 直连 Wayback 在当前环境中容易超时。
- 当前可用代理为 `http://127.0.0.1:7900`，由 Clash Verge 提供。
- 使用代理后，服务端可以收到请求并返回 HTTP 响应，说明代理路径本身是可达的。

### 4.2 User-Agent 对比

已对同一类 Wayback 瓦片进行请求头对比：

| 请求头 | 结果 |
| --- | --- |
| `Mozilla/5.0 Batch Downloader` | 被 Wayback 间歇性或持续返回 `403` |
| 标准浏览器 User-Agent | 正常返回影像，`Content-Type: image/jpeg` |

这说明 `403` 不是单纯的坐标错误、空白瓦片或 Rust HTTP 库兼容性问题。请求身份特征是当前首要变量。

### 4.3 历史速度现象

- 旧脚本历史日志曾达到约 `20--30 tiles/sec`。
- 新版启动后曾出现并发连续收缩：

```
Adaptive concurrency reduced 8 -> 4
Adaptive concurrency reduced 4 -> 2
Adaptive concurrency reduced 2 -> 1
```

- 这与批量请求收到 `403` 后触发错误统计和并发降级的时间线一致。
- 因此，`2.1 tiles/sec` 不能作为 Rust 本身的性能结论；它是在请求被拒绝、重试和并发收缩之后测得的退化状态。

## 5. 根因链路

当前代码在两个入口中都设置了同一个自定义 UA：

| 实现 | 文件 | 位置 |
| --- | --- | --- |
| Python | `src/gansu_downloader/tiles.py` | `USER_AGENT` 常量及 `session.headers.update` |
| Rust | `rust-downloader/src/main.rs` | 构造 `DownloaderConfig` 时的 `user_agent` |

请求失败链路如下：

```
自定义 UA
  -> Wayback 返回 403
  -> 当前瓦片尝试其他 URL 变体
  -> 每个变体的 403 都被记录
  -> 重试和退避增加
  -> 自适应并发把活跃请求数降低
  -> 实际吞吐下降，任务看起来像网络或 Rust 性能问题
```

项目说明已经写成“浏览器式 User-Agent”，但当前源码仍是 `Mozilla/5.0 Batch Downloader`。这是文档与实现不一致，必须在修复后一起回归检查。

## 6. 第二个独立问题：错误统计粒度

当前 Python 下载逻辑会对 URL 变体逐个调用并发控制器的 `observe_response(status)`。一个瓦片可能依次尝试多个 URL，因此一次瓦片失败可能产生多个 `403` 观察样本。

这会造成两个问题：

1. URL 兼容性探测被当成多个独立瓦片失败。
2. 自适应并发可能过早收缩到 1，放大了单个服务端拒绝对整体吞吐的影响。

推荐的语义是：

- 请求级统计仍保留每一个 HTTP 响应，便于诊断。
- 并发控制只观察“瓦片级最终结果”，或者明确区分可恢复的 URL 变体 `403` 与真正的瓦片失败。
- 只有所有 URL 变体和重试都失败时，才把该瓦片作为并发失败样本。

Rust 版本也应保持同一语义，避免 Python 和 Rust 在相同服务响应下产生不同的并发行为。

## 7. 已有实现的优点

当前版本并非需要推倒重来，以下能力应保留：

- 缓存路径与旧流程兼容，适合断点续传。
- 临时文件成功后再替换，避免产生伪完整 JPEG。
- 流式响应降低单次请求内存占用。
- 连接池和 keep-alive 可减少 TLS/连接建立开销。
- in-flight 窗口限制了大区域任务的排队内存。
- `Retry-After` 和指数退避为服务端限流预留了处理路径。
- Python 和 Rust 都能输出下载统计，便于按真实数据评估吞吐。
- Rust 下载器会报告失败瓦片，不把部分完成误报为完整成功。

## 8. 推荐修复顺序

### P0：恢复可用性（已完成）

目标是先让单瓦片稳定返回影像。

1. 将 Python 与 Rust 的 UA 统一为标准浏览器 UA。
2. 在 Python 测试中断言请求头包含该 UA，且不包含 `Batch Downloader`。
3. 在 Rust 测试或配置层确保最终 `reqwest::Client` 使用相同 UA。
4. 只使用当前可用代理做单瓦片验证，不启动区域批量下载。

### P1：修正并发反馈（已完成）

目标是让并发控制反映真实服务状态。

1. 区分“URL 变体尝试失败”和“瓦片最终失败”。
2. 记录瓦片级成功率、最终失败率和每个 URL 变体命中率。
3. 在标准 UA 生效后再调整并发，不要用 403 状态下的速度决定并发上限。

### P2：小样本基准（已完成首轮）

建议按以下顺序测量：

| 阶段 | 样本 | 目的 |
| --- | ---: | --- |
| 冷缓存单瓦片 | 1 | 验证 UA、代理、响应类型和缓存写入 |
| 冷缓存小批次 | 32--100 | 观察错误率、首选 URL 和稳定并发 |
| 冷缓存基准批次 | 500--1000 | 比较 Python/Rust 的实际网络吞吐 |
| 新疆单区域 | 1 个区域 | 验证断点续传、磁盘和拼接链路 |
| 新疆补充任务 | 9 个区域 | 只有前面全部通过后再恢复 |

基准必须同时记录：

- 总瓦片数和缓存命中数。
- 实际下载瓦片数与字节数。
- `403/429/5xx`、连接错误和最终失败数。
- 总耗时、瓦片/秒和 MiB/秒。
- 实际并发变化轨迹。
- 代理、Wayback 版本、分辨率和磁盘位置。

## 9. 新疆补充任务规模

用户指定的区域为 `77, 78, 79, 80, 81, 82, 83, 86, 87`，来自：

```
E:\postGraduationProject\xinjiang\work_xj_last15\region_estimate.generated.csv
```

当前估算如下：

| 区域 ID | 区域 | 瓦片数 |
| ---: | --- | ---: |
| 77 | 巩留县 | 15,570 |
| 78 | 新源县 | 16,362 |
| 79 | 昭苏县 | 22,152 |
| 80 | 特克斯县 | 16,113 |
| 81 | 尼勒克县 | 30,464 |
| 82 | 塔城市 | 9,520 |
| 83 | 乌苏市 | 34,164 |
| 86 | 托里县 | 47,545 |
| 87 | 裕民县 | 15,914 |
| **合计** |  | **207,804** |

此前库存统计约有 `3,472` 张已有缓存，待下载量约为 `204,332` 张。该数字用于任务规划，正式恢复前应通过只读清点再次确认；清点不应删除或移动任何缓存文件。

## 10. 恢复任务的安全门

在 P0 和 P1 完成前，不恢复 9 个区域的批量任务。恢复时按以下门槛执行：

### 网络与请求门

- 代理探测成功。
- 标准浏览器 UA 的单瓦片请求返回 `2xx`。
- `Content-Type` 为 `image/*`。
- 成功响应能写入非空缓存文件。

### 稳定性门

- 32--100 张冷缓存瓦片连续完成。
- 无持续的并发 `8 -> 4 -> 2 -> 1` 级联收缩。
- 最终失败数为 0，或每个失败均有可重试、可定位的记录。
- 重跑时缓存命中路径不会访问网络。

### 数据完整性门

- 瓦片文件非空且可由 Pillow/影像工具打开。
- 区域拼接输出尺寸与估算 CSV 一致。
- 中断后再次运行可以继续，不覆盖已有有效缓存。
- 最终 GeoTIFF、TFW、PRJ 及 ArcGIS 元数据完整。

## 11. 变更状态

| 优先级 | 变更 | 状态 |
| --- | --- | --- |
| P0 | Python 使用标准浏览器 UA | 已完成 |
| P0 | Rust 使用标准浏览器 UA | 已完成 |
| P0 | 请求头回归测试 | 已完成 |
| P0 | ArcGIS 中文路径参数兼容 | 已完成 |
| P1 | URL 变体不重复触发并发降级 | 已完成（Python） |
| P1 | 统一 Python/Rust 的失败分类和统计口径 | 部分完成；Rust 保留请求级失败摘要 |
| P2 | 单瓦片、小批次、冷缓存基准 | 已完成首轮 |
| P2 | 恢复新疆 9 区域补充任务 | 明确暂停 |

高速 Rust 实测参数：

```powershell
--concurrency 192 --retries 2 --connect-timeout-seconds 3 --read-timeout-seconds 5
--proxy http://127.0.0.1:7900
```

这组参数在当前代理路径达到约 `177.29 tiles/sec`。`224` 并发虽然中段超过
`280 tiles/sec`，但尾部慢请求使全程降到约 `41 tiles/sec`，因此不推荐继续
堆高并发。下载速度应以“全部瓦片完成后的最终平均值”为验收口径。

## 12. 关键文件索引

| 文件 | 关注点 |
| --- | --- |
| `src/gansu_downloader/tiles.py` | UA、代理、会话、URL 变体、重试、并发控制、缓存 |
| `src/gansu_downloader/batch.py` | Wayback 预检、任务编排和统计传递 |
| `src/gansu_downloader/cli.py` | 配置和命令行参数入口 |
| `tests/test_tiles.py` | 缓存、流式写入、403 回退、代理、自适应并发测试 |
| `rust-downloader/src/main.rs` | Rust CLI 参数和下载器配置 |
| `rust-downloader/src/lib.rs` | Rust HTTP 客户端、重试、并发、缓存和摘要 |
| `rust-downloader/README.md` | Rust 构建、运行和基准示例 |
| `E:\postGraduationProject\xinjiang\work_xj_last15\region_estimate.generated.csv` | 新疆区域瓦片范围与数量 |

## 13. 验证命令清单

后续源码修复后，建议依次运行：

```
python -m pytest -q
python -m compileall -q src tests
git diff --check

cd rust-downloader
cargo test --all
cargo clippy --all-targets --all-features -- -D warnings
cargo build --release
```

验证顺序应先完成测试和静态检查，再执行单瓦片网络验证，最后才考虑新疆区域任务。任何失败都应保留日志和统计，不通过删除缓存来“清理”结果。

## 14. 最终判断

当前问题首先应按 HTTP 请求兼容性问题处理。换 Rust 并不能绕过服务端对请求身份的判断；Rust 只有在请求能够稳定成功后，才可能通过更低的运行时开销和更适合的异步并发提高吞吐。当前真实任务已经证明，在本机代理路径下，Rust 纯下载约 `177 tiles/sec` 是可复现的可接受水平；Python 端到端任务还会叠加 Pillow 拼接和 ArcGIS 裁剪耗时，不能直接与纯下载数字比较。

因此，项目的正确推进顺序是：

```
统一标准浏览器 UA
  -> 修正错误统计粒度
  -> 单瓦片验证
  -> 小样本测量
  -> 再比较 Python/Rust
  -> 最后恢复新疆批量下载
```

