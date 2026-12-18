# 部署与调用

适用代码：RC5。PDFium 生命周期修复和图片子节点文字导出已包含；OCR 判定、
模型和表格逻辑在本次发布准备中没有新增修改。

## 1. 准备环境

宿主支持 Linux ARM64 或 AMD64，安装 Docker Engine。Compose 方式还需要
Docker Compose v2。容器自带 Python、CPU 推理依赖、模型和中文字体，不需要 GPU。

下例为 **64 CPU / 128G** 机器，容器分配 64 CPU / 96G，使用 8 个解析进程，
每进程 8 个推理线程。解析进程可同时处理同一长 PDF 的不同页块，也可处理不同
任务。`workers × threads` 是重模型推理预算，辅助线程另计。

4 CPU / 8G 机器可改为 `DOCLING_WORKERS=2`、`DOCLING_THREADS=2`、
`DOCLING_LAYOUT_BATCH_SIZE=4`、`DOCLING_CHUNK_PAGES=8`，容器使用
`--cpus 4 --memory 6g`。实际峰值取决于页面复杂度；线程预算必须不超过可用 CPU。

## 2. 镜像与配置

线上阿里云 VPC 拉取地址：

```bash
DOCLING_IMAGE='huahuo-docker-hub-registry-vpc.cn-beijing.cr.aliyuncs.com/ai_service/docling-cpu:1.0.0-rc.5-4d91d1e'
docker pull "$DOCLING_IMAGE"
```

统一标签包含 `linux/arm64` 和 `linux/amd64`。其多架构清单摘要为
`sha256:4800b96e2ef6cf633b94cdf31ccd7a792b63aa04e67f7c22eabc774045b542cc`。
VPC 地址只能从对应内网访问，并需要镜像仓库拉取权限；自行构建步骤见 README。

在源码根目录执行：

```bash
sudo install -d -m 700 /opt/docling-cpu
sudo install -m 600 examples/runtime.env.example /opt/docling-cpu/runtime.env
sudoedit /opt/docling-cpu/runtime.env
```

复制配置只用于首次部署；已部署时直接编辑原配置，避免覆盖已有 OSS 凭据。
模板已包含 8×8、accurate、200 DPI、FP32、预热和 3000 秒页块超时。OSS 模式必须
填写以下内容，凭据只放在运行配置中：

```dotenv
DOCLING_STORAGE=oss
ALIYUN_RAM_ACCESS_KEY_ID=
ALIYUN_RAM_ACCESS_KEY_SECRET=
ALIYUN_RAM_SECURITY_TOKEN=
STORAGE_ALIYUN_OSS_REGION=cn-beijing
STORAGE_ALIYUN_OSS_ENDPOINT=https://oss-cn-beijing-internal.aliyuncs.com
STORAGE_ALIYUN_OSS_BUCKET=
STORAGE_ALIYUN_OSS_KEY_PREFIX=huahuo/resources
```

安全令牌仅在使用 STS 时填写。bucket、区域和 endpoint 须相互匹配。
本地存储测试可改用 `examples/runtime.local.env.example`，其资源接口会明确
标记本地存储，不能据此声称已上传 OSS。

## 3. 启动与重启

首次启动：

```bash
docker run -d \
  --name docling-cpu \
  --init \
  --restart unless-stopped \
  --pull never \
  --cpus 64 \
  --memory 96g \
  --env-file /opt/docling-cpu/runtime.env \
  -e DOCLING_HOST=0.0.0.0 \
  -e DOCLING_PORT=8000 \
  --mount type=volume,source=docling-cpu-data,target=/data \
  -p 0.0.0.0:18127:8000 \
  --health-start-period 660s \
  --log-driver json-file \
  --log-opt max-size=20m \
  --log-opt max-file=3 \
  "$DOCLING_IMAGE"
```

服务监听所有容器接口，宿主端口为 18127。接口自身没有用户鉴权，生产放在业务
内网或有鉴权的网关之后。等待各进程模型预热后检查：

```bash
curl --noproxy '*' http://127.0.0.1:18127/health
curl --noproxy '*' http://127.0.0.1:18127/ready
curl --noproxy '*' http://127.0.0.1:18127/info
```

`/health` 表示 HTTP 服务可用；`/ready` 才表示工作进程就绪。`/info` 可核对
CPU 预算、OCR DPI、表格模式和存储后端。

原参数下仅重启用 `docker restart docling-cpu`。修改 env 文件或镜像后，需要在
任务空闲、结果已领取时执行 `docker stop docling-cpu`、`docker rm docling-cpu`，
再运行上述启动命令。镜像升级先拉取成功，再替换容器。保留同一数据卷；未领取
正文和任务状态不会跨重启保留。不要切换为另一个 Compose 数据卷来替代已有卷。

新部署也可使用 `examples/compose.deploy.yaml`：将它复制为部署目录的
`compose.yaml`，将 `examples/deploy.env.example` 复制为 `.env`，并将填写后的
配置放在同目录 `runtime.env`，执行 `docker compose up -d`。不要与上述同端口
的 `docker run` 实例同时启动。

## 4. 异步调用

检查服务后，生成原文档 UUID 和本次解析 UUID。已有原文档 UUID 应复用；
已有本次任务的 `job_id` 时直接查询原任务，不重复提交。

```bash
DOCLING_URL='http://127.0.0.1:18127'
DOCLING_SOURCE_ID="$(python3 -c 'import uuid; print(uuid.uuid4())')"
DOCLING_PARSE_ID="$(python3 -c 'import uuid; print(uuid.uuid4())')"
curl --noproxy '*' "$DOCLING_URL/extract-async" \
  -F 'files=@/absolute/path/document.pdf' \
  -F "file_contexts=[{\"source_resource_id\":\"$DOCLING_SOURCE_ID\",\"parse_run_id\":\"$DOCLING_PARSE_ID\"}]"
```

HTTP 202 返回 `job_id`。多个文件按上传顺序提供等量 `file_contexts`。
省略 `config` 沿用服务端默认质量和 OSS 配置；只验证某些 PDF 物理页时可以增加
`-F 'config={"page_range":[81,96]}'`。范围从 1 开始，包含首尾页。

将响应中的 job ID 填入下例，每 3 秒查询一次，直至 `state` 为 `completed`、
`failed` 或 `cancelled`：

```bash
DOCLING_JOB_ID='从提交响应取得的-job_id'
curl --noproxy '*' "$DOCLING_URL/jobs/$DOCLING_JOB_ID"
```

客户端不必设置整个解析任务的总等待上限。暂时连接错误应退避后查询同一 job ID；
网络错误不是解析超时，不要自动重提或取消。提交阶段断线而未取得 job ID 时，
不要自动重发 POST，应先确认服务是否已受理。

任务终态且 `result_state=available` 后，领取一次完整结果：

```bash
curl --noproxy '*' "$DOCLING_URL/jobs/$DOCLING_JOB_ID/result"
curl --noproxy '*' "$DOCLING_URL/parse-runs/$DOCLING_PARSE_ID/resources"
```

示例将响应送到终端；程序接入时直接在内存解析响应，不需要落盘。
`/result` HTTP 200 的正文结构为：

```text
result.summary.inputs / results / errors
result.errors[]
result.results[i].content
result.results[i].pages / tables / images
result.results[i].processing_warnings
result.results[i].kb.uploaded_resources
result.results[i].metadata.additional.metrics
```

`completed` 不代表每个文件成功，必须检查 summary.errors 和 errors。
完整领取会消费结果，再次领取可能为 HTTP 410；不要把领取接口当作轮询接口。
查询资源清单不会消费正文；没有图片时清单为空可能正常。

## 5. 其余接口与限制

| 接口 | 用途 |
|---|---|
| `POST /extract` | 同步解析；直接返回批次，没有外层 result |
| `HEAD /jobs/{id}/result` | 检查结果可用性，不消费 |
| `POST /jobs/{id}/ack` | 显式消费已完成结果 |
| `POST /jobs/{id}/cancel` | 取消任务并替换执行该任务的进程 |
| `GET /resources/{uuid}` | 仅本地存储模式提供资源 |
| `GET /docs`、`GET /openapi.json` | 完整请求字段与接口说明 |

可通过 multipart `callback_url` 接收完整结果。HTTP 2xx 回调响应会消费结果，
客户端以稳定的 `event_id` 幂等处理；最多尝试三次。回调失败保留结果供查询。
内网回调主机须在 `DOCLING_CALLBACK_ALLOWED_HOSTS` 明确列出；禁止元数据/链路
本地目标，不使用环境代理或跟随重定向。不使用回调时省略该字段。

代码默认单文件上限 100 MiB、请求上限 200 MiB（含 multipart 开销）、结果上限
64 MiB、每文件最多 2000 页。实际限制以部署配置和 `/info` 为准。页块执行超时
默认 3000 秒；明确 HTTP 413 或服务端超时应如实处理，不能静默降低识别质量。
排队或未消费结果达到容量限制时返回 HTTP 429。结果未消费前无自动 TTL；消费
回执默认保留 300 秒。

`metrics.wall_seconds` 是单个输入的服务端墙钟时间。`parse_wall_seconds` 从文件处理开始计至最后一个页块返回，包含页块排队、解析和图片编码。`publish_wall_seconds` 记录结果图片的存储和组装时间，无图片资源时为 0。`metrics.seconds` 和 `pipeline_seconds` 为并行页块累计耗时。`ocr_calls` 记录实际 OCR 调用数。

`job_queue_seconds` 记录作业入队后等待执行的时间，`chunk_queue_max_seconds` 记录等待最久的页块。启用 PDF 原生分流时，慢路径页面带有 `native_rejection_reason`，请求级计数位于 `native_rejections`。`restored_pdf_formulas` 统计从原生字符坐标恢复的公式。

`DOCLING_UPLOAD_CONCURRENCY` 限制同一服务的同时图片发布数，默认 4。Markdown 中的图片引用按原始页序组装。OSS 回执的上传耗时以每文件 `oss_upload_ms.p50` 和 `oss_upload_ms.p95` 报告，计入该对象的重试和已有对象校验。每份文件的阶段指标也会写入带作业 ID 的服务日志。`/ready` 的 Worker 条目包含进程架构 `architecture` 和 PyTorch 报告的 `cpu_capability`。

可通过请求配置 `{"native_fast_path":true}` 试用 PDF 原生文字快路径。它只处理能直接提取普通单栏文本的页面，其他页继续使用 Docling。选页和图片导出沿用同一个接口。

当 Docling 定位到公式却无法生成表达式时，Markdown 会在原位置显示 `[Unresolved formula]` 和可用的原始字符，`processing_warnings` 提供页码和已有坐标。专用公式识别需要独立的模型，本服务仍将其列为能力缺口。


### 文件级错误与冷启动诊断

异步批次 `completed` 表示结果已结算；每个 `input_index` 仍须检查 `results` 或 `errors`。文件错误保留原有 `error`、`message` 并提供稳定的 `code`、`stage`、`retryable`：

| code（前缀 `DOCUMENT_EXTRACTION_`） | stage | retryable |
|---|---|---|
| `INPUT_INVALID` | input | false |
| `LIMIT_EXCEEDED` | limit | false |
| `CONVERSION_FAILED` / `IO_FAILED` | conversion | true |
| `WORKER_EXITED` / `WORKER_TIMEOUT` | worker | true |
| `STORAGE_FAILED` | storage | true |
| `RESOURCE_INTEGRITY_FAILED` | storage | false |

未明确判断为输入错误的转换异常保留重试能力。确定性输入拒绝和已完成解析后的结果大小限制无需重新启动 CPU 进程。存储完整性检查失败不返回未确认的图片结果。任务领取、ACK、回调与结果消费继续使用既有协议。

`/health` 中的 worker 启动信息增加 `import_seconds`、`initialization_seconds`、`warmup_seconds` 和 `startup_seconds`。`CPU pool ready` 日志给出从创建进程池到全部可用的耗时，用于与 ACK 节点分配、容器启动和 Server 就绪观察的时间戳对照。
