# MinerU 精准解析 API 参考（v4）

来源：MinerU 官网文档 <https://mineru.net/apiManage/docs>（静态版 <https://mineru.net/doc/docs/index.html>），核对日期：2026-12-30。配额、模型和接口可能调整，以官网为准。

本技能只使用下面的 **精准解析 API**（需要 Token）。官网另有免 Token 的 Agent 轻量解析 API，本技能有意不使用它：它的限制更严（10MB/20 页）、只输出 Markdown，不适合作为本技能的主路径。

## 认证与限制

- Base URL：`https://mineru.net`
- 所有 API 请求带 `Authorization: Bearer <token>`，`Content-Type: application/json`。
- Token 创建：<https://mineru.net/apiManage/token>。有效期和配额以官网为准。
- 文件大小：≤ 200MB；页数：按账号/服务端实际限制为准（官方文档页有写 ≤600 页也有写 ≤200 页，实测不少账号单次超过 200 页即报 `-60006`，宜按实际报错调整分段）；单次批量申请链接 ≤ 200 个文件（本技能一次只传一个文件）。
- 支持文件类型：PDF、图片（png/jpg/jpeg/jp2/webp/gif/bmp）、DOC/DOCX、PPT/PPTX；HTML 源文件必须用 `MinerU-HTML` 模型，不能导出额外格式。
- 网络提示：文档指出 GitHub、AWS 等国外 URL 可能请求超时（URL 模式）；本技能用本地上传，不依赖远程 URL。
- 文档当前描述：每个账号每天 2000 页最高优先级解析额度，超出后优先级降低（可能调整）。

## 本地文件解析流程

### 1. 申请上传链接并提交任务

`POST /api/v4/file-urls/batch`

```json
{
  "files": [
    {
      "name": "paper.pdf",
      "data_id": "可选，业务数据 ID",
      "is_ocr": false,
      "page_ranges": "2,4-6"
    }
  ],
  "model_version": "vlm",
  "language": "ch",
  "enable_formula": true,
  "enable_table": true,
  "extra_formats": ["docx", "html"]
}
```

字段说明：

| 字段 | 说明 |
| --- | --- |
| `files[].name` | 文件名，必须带正确后缀（任务结果用它匹配） |
| `files[].is_ocr` | 是否 OCR，默认 false；只在 `pipeline` / `vlm` 模型有效 |
| `files[].data_id` | 可选，解析对象的数据 ID，≤128 字符；本技能用文件 SHA-256 前缀 |
| `files[].page_ranges` | 可选，如 `"2,4-6"`、`"1-600"`、`"2--2"`（倒二页） |
| `model_version` | `pipeline`、`vlm`（推荐）或 `MinerU-HTML` |
| `language` | 默认 `ch`；仅对 `pipeline`、`vlm` 生效 |
| `enable_formula` / `enable_table` | 默认 true；仅对 `pipeline`、`vlm` 生效 |
| `extra_formats` | 可选，`docx`、`html`、`latex` 中的一个或多个；默认导出 Markdown + JSON |

响应：

```json
{
  "code": 0,
  "msg": "ok",
  "data": {
    "batch_id": "2bb2f0ec-a336-4a0a-b61a-241afaf9cc87",
    "file_urls": ["https://..."]
  }
}
```

### 2. 上传文件

对 `data.file_urls[i]` 发送 `PUT` 上传对应文件：

- 上传链接有效期 **24 小时**，必须在有效期内完成上传；
- `PUT` 时**不要设置 `Content-Type`** 请求头，否则签名上传可能返回 403；
- **上传完成后不需要再调用提交任务接口**；服务端会自动扫描已上传文件并提交解析；
- 单次申请链接不能超过 200 个。

### 3. 查询批量结果

`GET /api/v4/extract-results/batch/{batch_id}`

响应 `data.extract_result` 为列表，每项包含：

| 字段 | 说明 |
| --- | --- |
| `file_name` | 文件名 |
| `state` | `waiting-file`、`pending`、`running`、`converting`、`done`、`failed` |
| `full_zip_url` | `done` 时的结果 ZIP 下载链接 |
| `err_code` | `failed` 时可能返回的错误码（如页数超限 `-60006`，可能为数字或字符串，不保证总有） |
| `err_msg` | `failed` 时的错误信息 |
| `data_id` | 提交时传入的 data_id |
| `extract_progress.extracted_pages` / `total_pages` | `running` 时的页进度 |

### 4. 下载并读取结果

ZIP 内通常包含：

- `full.md`：Markdown 解析结果（本技能主要读取它）；
- `*_content_list.json`：按版面块组织的内容列表，含 `page_idx` 等字段，适合结构化提取与页码引用；
- `*_middle.json`、`*_model.json`、`layout.json`：中间处理/模型推理/版面信息；
- `images/`：Markdown 中引用的图片；
- 请求了 `extra_formats` 时还有 docx/html/latex 等文件。

HTML 源文件的输出略有不同（`full.md` 为 Markdown，`main.html` 为提取后正文 HTML）。输出文件说明见 <https://opendatalab.github.io/MinerU/reference/output_files/>。

## 单文件 URL 模式（本技能未使用）

- `POST /api/v4/extract/task`，请求体包含 `url`、`model_version` 等，返回 `data.task_id`。
- `GET /api/v4/extract/task/{task_id}`，`done` 时返回 `data.full_zip_url`。
- 请求体字段（如 `is_ocr`、`page_ranges`、`extra_formats`、`no_cache` 等）与本地批量模式基本对应，详见官网文档。

URL 批量模式为 `POST /api/v4/extract/task/batch`，查询仍用 `/api/v4/extract-results/batch/{batch_id}`。本技能只解析本地文件，不需要这些接口。

## 常见错误码

| 错误码 | 说明 / 应对 |
| --- | --- |
| `A0202` | Token 错误：检查变量值、Bearer 前缀，或更换新 Token |
| `A0211` | Token 过期：重新创建 Token，更新用户变量并重启 DSH |
| `-500` / `-10002` | 传参错误：检查参数类型和 Content-Type |
| `-10001` | 服务异常：稍后重试 |
| `-60001` | 生成上传 URL 失败：稍后重试 |
| `-60002` | 文件格式匹配失败：检查文件名后缀 |
| `-60003` | 文件读取失败：文件损坏，重新上传 |
| `-60004` | 空文件 |
| `-60005` | 文件大小超出限制（>200MB） |
| `-60006` | 文件页数超出单次限制（不一定到 600 页，部分账号/接口为 200 页）。不要 `--force` 原样重跑：PDF 用 `--pages` 按实际上限分段（注意分段 `page_idx` 重编号），非 PDF 外部拆分文件；详见 `../SKILL.md` 的「长 PDF 与页数超限」 |
| `-60007` | 模型服务暂时不可用 |
| `-60008` | 文件读取超时（URL 模式） |
| `-60009` | 任务提交队列已满 |
| `-60010` | 解析失败：稍后重试 |
| `-60011` | 获取有效文件失败：确认文件已上传完成 |
| `-60012` | 找不到任务：task_id 无效或已删除 |
| `-60013` | 无权访问该任务（只能访问自己提交的任务） |
| `-60014` | 删除运行中的任务 |
| `-60015` / `-60016` | 文件转换失败：可尝试手动转 PDF 或重试 |
| `-60017` | 重试次数达到上限 |
| `-60018` | 每日解析任务数量已达上限 |
| `-60019` | HTML 解析额度不足 |
| `-60020` | 文件拆分失败 |
| `-60021` | 读取文件页数失败 |
| `-60022` | 网页读取失败（URL 模式） |

## 本技能脚本的缓存与状态

- 缓存键：`SHA-256(文件字节) + 生效解析参数`（模型、`language`、`is_ocr`、公式/表格开关、`pages`、`extra_formats`）。
- 结果目录：`<cache_dir>/entries/<sha前20位>/<参数哈希>/result/`；完成标记为同级的 `meta.json`。
- 任务记录：同级的 `task.json`。提交成功后立即写入（包含 batch_id、签名上传链接、是否已上传）；上传、轮询、下载任一阶段中断，重新运行同一命令都会续做，不会重复创建任务。
- 状态为 `done` 但下载失败时，`task.json` 保留 `zip_url`；之后只重试下载，不重新解析。
- Token 只从环境变量 `MINERU_API_TOKEN` 读取，不落盘，不写入任务/元数据，不出现在日志中。
