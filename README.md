# huahuo-doc-parse

基于 Docling 的纯 CPU 文档解析服务，支持 ARM64 和 AMD64。原生文字优先，
对 PDF 中需要识别的嵌入图片区域执行 OCR，输出正文、结构化表格、图片资源与
适合知识库接入的 KB Markdown。它是独立服务，不依赖 Xberg 运行。

当前服务代码对应 `1.0.0-rc.5-4d91d1e`，保留 PDFium 并发句柄释放修复和图片
子节点文字的完整 Markdown 导出。本次公开源码整理没有增加 OCR 调用或修改
表格模型。

## 能力

- PDF、DOCX、PPTX、XLSX、HTML、Markdown、TXT、CSV，以及常见图片格式。
- 常驻解析进程、长 PDF 分块并行、CPU 推理线程预算和启动预热。
- pypdfium2、Heron 布局、TableFormer 表格、RapidOCR PP-OCRv4；运行时离线加载模型。
- 同步/异步任务、结果消费、回调、按解析批次查询资源。
- 本地存储或阿里云 OSS；存储确认后才产生对应的 KBIMAGE 标签。

OCR 只处理实际图片边界，不因文字稀疏而自动扩大到整页；实际铺满页面的扫描图
仍会识别。DOCX/PPTX 可识别嵌入图片；旧二进制 `.doc`、`.ppt`、`.xls` 不支持。

## 部署

完整步骤、配置、异步调用和重启说明见 **[部署与调用](docs/usage.zh-CN.md)**。

GitHub Actions 的 `Docling CPU` 工作流在 `main` 校验通过后调用 Node01，向
FunASR 同账号的 ACR 发布 `linux/amd64` 和 `linux/arm64` 镜像。使用运行摘要中的
`镜像地址@sha256:…` 部署。发布接入见 [Node01 镜像发布](docs/publish-acr.zh-CN.md)。

历史 RC5 镜像的内网地址：

```bash
docker pull huahuo-docker-hub-registry-vpc.cn-beijing.cr.aliyuncs.com/ai_service/docling-cpu:1.0.0-rc.5-4d91d1e
```

公开源码不等于镜像仓库匿名可拉取；也可以从源码自行构建。模型权重不提交 Git，
构建前按固定清单下载并验证：

```bash
uv sync --frozen --python 3.11
.venv/bin/python scripts/prepare_models.py
docker build -t docling-cpu:local .
docker compose up -d
curl --noproxy '*' http://127.0.0.1:18127/ready
```

开发 Compose 使用本地存储，配置为 4 个进程×2 个推理线程，8 CPU / 14G 内存
上限，只绑定 `127.0.0.1`。生产部署模板单独配置监听地址、OSS 和资源预算。
首次构建需要联网获取依赖及约 524 MiB 模型；服务运行时不再下载模型。

## 接入

每个输入对应一组合法 UUID：`source_resource_id` 标识原文档，`parse_run_id`
标识本次解析。省略请求 `config` 即沿用服务端默认配置。

```bash
curl --noproxy '*' http://127.0.0.1:18127/extract-async \
  -F 'files=@/absolute/path/document.pdf' \
  -F 'file_contexts=[{"source_resource_id":"11111111-1111-4111-8111-111111111111","parse_run_id":"22222222-2222-4222-8222-222222222222"}]'
```

收到 HTTP 202 后保留 `job_id`，查询 `/jobs/{job_id}`。完成后从
`/jobs/{job_id}/result` 领取一次完整结果，并检查文件级错误。

内部调度器可在提交前生成 UUID，并调用 `PUT /jobs/{job_id}?submit_before=<Unix 毫秒时间戳>`。
重复提交同一未过期的 ID 不会再次执行解析。连接中断后，使用相同参数查询
`GET /jobs/{job_id}`，可区分已接收、上传中、尚未接收和提交已过期。
只有返回该 ID 的 `410 submission_expired` 才证明迟到的上传也无法再启动解析。
这些示例 UUID 仅用于说明，新解析应使用新的 `parse_run_id`。

## 验证和边界

```bash
uv sync --frozen --python 3.11
.venv/bin/pytest -q
.venv/bin/ruff check service tests scripts
```

RC5 的 81 项回归，以及选页和 DOCX/PPTX 真实模型检查已通过；另有用户报告
ARM64 全文任务成功。这些验证不代表所有文档或持续负载均已覆盖。

复杂表格仍可能出现列错位、错误合并和邻近数字混入；`merged_cells` 是模型预测，
不代表一定符合原表。财务数据应核对原文。保留 FP32、accurate 表格和 200 DPI
能控制部分质量风险，但不保证完全准确。

任务结果不跨服务重启持久化；多个实例需要保持任务路由。依赖版本见
[pyproject.toml](pyproject.toml) 和 [uv.lock](uv.lock)，模型来源及校验和见
[model-manifest.json](model-manifest.json)，资源协议来源见 [provenance.json](provenance.json)。
