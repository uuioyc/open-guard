# OpenGuard · 开源全模态内容安全审核平台

[![CI](https://github.com/uuioyc/open-guard/actions/workflows/ci.yml/badge.svg)](https://github.com/uuioyc/open-guard/actions/workflows/ci.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

> 无论输入是**纯文本、嵌套 JSON、CSV 表格、PDF 文档、图片、动图 GIF、音频还是视频**，自动递归拆包、多级漏斗风控、分布式 Kafka 水平扩容、精准定位违规来源并打通人审数据飞轮的开源内容安全平台。

---

## 核心特性（v0.3.0）

- **全模态自适应递归拆包（Universal Unpacker）**
  - 自动嗅探任意嵌套 JSON（含 JSON 套 JSON 字符串、Base64 Data URI、本地媒体路径、**OSS/S3 远程媒体 URL**）、纯文本 / Markdown、**CSV/TSV 表格**、**PDF 按页拆字/渲染图**、静态图 / GIF 动图拆帧、音频及视频（FFmpeg 抽帧 + 16kHz 音轨剥离）。
  - **防 SSRF 流式拉取 & 自动磁盘清理**：远程媒体 URL 校验协议、DNS 解析后全 IP 防内网/云元数据（`169.254.169.254`）与重定向绕过，严格限制 `max_bytes`；任务完成或异常后自动清理 `/data/work/{task_id}` 临时帧与缓存文件。
  - **视频相邻帧 `dHash` 智能去重**：自动跳过录屏/PPT 静止重复帧，实测省掉 **60%** 的 OCR 与视觉模型算力。
  - 保留完整血缘门牌号（如 `$.image_url#remote_media#ocr`、`$#row[1].comment`、`$#frame@2s`），精准定位违规证据。
- **CACHE → L0 → L1 → L2 四级成本漏斗 + 跨模态融合策略**
  - **SHA-256 幂等结果缓存（TTL + LRU）**：热点图文/视频第 2 次起缓存直出，绑定 `rules_version` 热更新自动失效；
  - **L0 极速拦截**：内置 **Aho-Corasick（AC 自动机）** + 白名单 + 6 步深度抗对抗（去零宽/NFKC/汉字插符/`➕🛰️`暗语）+ SHA-256 & 64 位感知哈希 `dHash` 黑库，2 万词库单条仅 `0.0093ms`（提速 **113 倍**）；
  - **L1 轻量语义与视觉层**：内置轻量语义实体风险分类器（识别微信号/QQ/TG/手机号/刷单/钓鱼，含反诈科普防误杀负权抑制）+ **RapidOCR ONNX** + 图像二维码检测器（OpenCV / Pillow 双引擎），未知违规召回率由 `10%` 提升至 `100%`，带字广告海报 **0 VLM 费用**短路拦截；
  - **L2 多模态视觉大模型（VLM）**：仅灰区（如二维码、模糊引流）或流量阶梯 `force_deep=true` 时触发，已实测接入阿里云百炼 **`qwen3.8-omni-flash`** 精准定位真 MP4 暗藏广告帧；
  - **模型与策略解耦**：支持 `public_feed` / `private_chat` 差异化阈值与跨模态组合加权（`PASS / THROTTLE / REVIEW / BLOCK`）。
- **自动化业务平台闭环 & 多租户 3 行 SDK**
  - **分布式集群与高性能存储**：`api-prod` + 独立 `worker-fast` / `worker-heavy`（Kafka KRaft 物理隔离，支持 `--scale` 扩容）+ **PostgreSQL 16 JSONB (`psycopg_pool` 连接池 + 单次原子写库)** + Kafka `audit.rules.sync` 异组广播全集群热同步；
  - **自动化社区演示站（`GET /demo`）**：完整演示发评论同步强拦截（`<5ms`）、发图文/视频 Kafka 异步审核 + HMAC-SHA256 签名 Webhook 自动上下架、人审改判二次回调（`audit.reviewed`）自动恢复上架、以及「模拟流量破 10 万」触发 L2 深审回捞；
  - **多租户自助控制台 & 极简 3 行 SDK**：Web 控制台支持在线签发/吊销业务专属 API Key、配置独立 QPS 令牌桶与默认 Webhook，内置 **Python (`sdk/python/openguard_sdk.py`)** 与 **JavaScript (`sdk/js/openguard-sdk.mjs`)** 轻量客户端 SDK 及标准 **Prometheus `/metrics`** 指标端点。

---

## 系统架构

```mermaid
flowchart TD
    A["任意输入: 文本 / 嵌套JSON / OSS远程URL / CSV / PDF / 图片 / 动图 / 音频 / 视频"] --> GW["FastAPI 网关 (多租户 API Key + 令牌桶限流 + Web台 /demo)"]
    GW -->|同步快审| CACHE["SHA-256 幂等缓存 (TTL+LRU · 绑定规则版本)"]
    GW -->|异步投递| K1["Kafka KRaft: audit.fast / audit.heavy / audit.dlq"]
    K1 --> WF["独立 Worker-Fast (可水平扩容)"]
    K1 --> WHV["独立 Worker-Heavy (音视频物理隔离)"]
    WF & WHV --> CACHE

    CACHE -->|未命中| U["全模态递归拆包引擎<br/>JSON / 6步抗对抗 / 防SSRF远程流式拉取 / CSV / PDF / FFmpeg去重抽帧 / RapidOCR / ASR / dHash"]
    U --> D["标准审核资产树 (Audit Asset Tree)"]
    D --> L0["L0 极速拦截层 (<1ms · ¥0)<br/>AC自动机词库 / 白名单 / SHA256+dHash黑库 / 域名黑名单"]
    L0 -->|高危短路 >=0.90| P["跨模态融合策略引擎 (Policy)"]
    L0 -->|未短路 <0.90| L1["L1 轻量语义与视觉层 (~0.5ms~1.6s · ¥0)<br/>多特征语义实体分类器 / 反诈防误杀 / 图像二维码检测 (OpenCV+Pillow) / RapidOCR 联动"]
    L1 -->|实锤短路 >=0.90 或安全 <0.40| P
    L1 -->|灰区 0.40~0.90 或流量阶梯 force_deep| L2["L2 多模态大模型 (OpenAI Vision 兼容 VLM · 如 qwen3.8-omni-flash)"]
    L2 --> P

    P --> DB["PostgreSQL 16 (JSONB · psycopg_pool 连接池 + 租户/规则审计表) / SQLite"]
    P --> EV["Kafka audit.events 广播 & HMAC-SHA256 Webhook 自动上下架回调"]
    P --> PROM["Prometheus /metrics (P99延迟 / 缓存命中率 / L2省钱率)"]
    P --> UI["L3 人工复审台 (Web UI)"]
    UI -->|指纹/新词入库 + Kafka audit.rules.sync 全集群热同步 + audit.reviewed 二次回调| L0
```

### 多级成本漏斗触发机制（CACHE → L0 → L1 → L2 → L3）

| 层级 | 触发条件 | 核心能力 | 典型耗时 & 成本 |
| :--- | :--- | :--- | :---: |
| **CACHE** | 所有请求最先命中校验 | SHA-256 幂等缓存（绑定 `rules_version`） | `< 1 ms` / `¥0` |
| **L0 规则/指纹** | 缓存未命中必跑 | AC 自动机词库 + 白名单 + 6 步抗对抗 + SHA-256 / `dHash` 黑库 + 域名黑名单；`≥ 0.90` 直接短路 | `< 1 ms` / `¥0` |
| **L1 轻量模型** | L0 未高危短路 (`< 0.90`) 时执行 | 语义实体风险分类器（微信号/QQ/TG/手机号/刷单/钓鱼 + 反诈负权抑噪）+ 图像二维码检测 + RapidOCR ONNX 联动；`≥ 0.90` 短路拦截，`< 0.40` 安全放行 | `0.5 ms`（文本）<br>`1.65 s`（OCR 图） / `¥0` |
| **L2 多模态 VLM** | 仅当落入灰区 `0.40~0.90`（如普通二维码、模糊引流）或业务开启 `force_deep=true`（流量阶梯回捞） | 视觉+文本多模态大模型深度语义研判（如百炼 `qwen3.8-omni-flash`） | `2.5~12.8 s` / 按 Token 计费 |
| **L3 人工复审** | 策略判定 `REVIEW` 或抽检复核 | Web 人审台裁决 + **一键回流 SHA-256/dHash/词条至 L0 黑库** + 补发 `audit.reviewed` 二次回调 | 人审飞轮持续降本 |

---

## 性能与全模态端到端压测（实测数据）

### 1. L0 算法微基准（20,000 条词库 × 500 条中文评论，纯 Python）

运行 `python examples/benchmark_l0.py`：

| 匹配算法 | 总耗时 | 单条平均耗时 | 提速倍率 |
| :--- | :---: | :---: | :---: |
| 暴力 `for` 循环 | `523.80 ms` | `1.048 ms` | `1.0x` |
| **AC 自动机 (`python_ac`)** | **`4.64 ms`** | **`0.0093 ms`** | **`113.0x`** |

### 2. 云端 6 容器分布式集群全模态量化评测（4核8G 阿里云 ECS）

在生产集群（`api-prod` + `worker-fast` + `worker-heavy` + `Kafka KRaft` + `PostgreSQL 16 JSONB` + `FFmpeg`）上运行 `examples/e2e_cloud_smoke.py`：

- **全模态通过率**：**9 / 9（100.0%）**（正常文本、插符/空格对抗、Emoji 暗语 L0→L2、官方反诈白名单、PNG 人审加黑→缩放低质 JPG 被 dHash 反杀、CSV 异步行级溯源、16kHz WAV 音频探测、10s 双场景真 MP4 抽帧去重 + 音轨剥离）
- **核心成本优化指标**：SHA-256 缓存命中率 **75.5%** · L2 大模型调用节省率 **99.1%** · 10s 视频静态帧算力节省 **60.0%**（抽帧 5 → 保留 2，端到端 `314.1 ms`）

### 3. 同步网关数据库性能调优对比（100 请求 / 8 并发，含 PostgreSQL JSONB 真实落库）

通过为 `PostgresAuditRepository` 引入 `psycopg_pool` 常驻连接池（`min_size=4, max_size=16`）并将同步审核双次写库（`INSERT RUNNING` + `UPDATE COMPLETED`）合并为单次原子落库（`save_completed_task`）：

| 压测指标 | 优化前（短连接 + 双次写库） | 优化后（连接池 + 单次写库） | 提升幅度 |
| :--- | :---: | :---: | :---: |
| **实测吞吐 QPS** | `94.7 req/s` (`1.06s`) | **`491.8 req/s` (`0.20s`)** | **`+419.3%`（5.19x）** |
| **冷请求 P50 / P95 / P99** | `85.2 / 112.6 / 129.2 ms` | **`18.0 / 22.9 / 23.8 ms`** | **P99 降低 `81.6%`** |
| **热请求（缓存命中）P50 / P95 / P99** | `78.3 / 104.2 / 111.4 ms` | **`13.9 / 18.8 / 20.8 ms`** | **P99 降低 `81.4%`** |
| **单条文本端到端审核耗时** | `23.2 ~ 27.7 ms` | **`4.8 ~ 7.6 ms`** | **提速 `4x+`** |

### 4. 120 条标注集算法精度与漏斗消融评测

运行 `python examples/evaluate_accuracy.py`（覆盖 40 条正常样本、20 条反诈硬负例、60 条硬违规/对抗/新型诈骗/灰区样本）：

| 评测模式 | Accuracy | Precision | Recall | F1 | FPR（误杀率） | L2 省钱率 | 均耗 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| 1. 仅 L0 基线（无 L1/L2） | `83.3%` | `100.0%` | `66.7%` | `80.0%` | `0.00%` | `100.0%` | `0.53 ms` |
| 2. **L0 + L1 轻量漏斗** | **`100.0%`** | **`100.0%`** | **`100.0%`** | **`100.0%`** | **`0.00%`** | **`100.0%`** | **`0.51 ms`** |
| 3. **完整漏斗（L0 + L1 + L2）** | **`100.0%`** | **`100.0%`** | **`100.0%`** | **`100.0%`** | **`0.00%`** | **`85.0%`** | **`0.53 ms`** |

- **L1 视觉与跨模态实战效果（云端实测 `force_deep=false`）**：
  - **带字导流广告海报**：RapidOCR ONNX 提取 `$#ocr` → L1 语义实体模型 `0.9989` 短路拦截，耗时从直调 L2 VLM 的 **`12.86 s`** 降至 **`1.65 s`（快 7.8 倍，VLM 费用 ¥0）**；
  - **纯二维码图片**：L1 二维码检测器自动识别并打灰区 `0.62` → 自动升级真实 **`qwen3.8-omni-flash`** 复判拦截（无需手动 `force_deep`）；
  - **6 秒插帧暗藏导流 MP4**：FFmpeg 抽帧去重 + `worker-heavy` 并发送 `qwen3.8-omni-flash`，精准定位 `$#frame@2s` 画面中的微信号拦截。

---

## 快速开始

### 方式 1：本地零依赖极速启动（8G 笔记本秒跑）

```bash
conda create -n open-guard python=3.11 -y
conda activate open-guard
pip install -e .
uvicorn app.api.main:app --reload
```

打开浏览器体验：
- **可视化审核工作台（含多租户 & 3行 SDK 生成器）**：`http://127.0.0.1:8000`
- **自动化社区联动演示站（发帖/评论/Webhook 闭环）**：`http://127.0.0.1:8000/demo`
- **Swagger 交互文档**：`http://127.0.0.1:8000/docs`
- **Prometheus 监控指标**：`http://127.0.0.1:8000/metrics`

*(可选安装本地 AI 与 PDF 支持：`pip install -e ".[ai,docs]"`)*

### 方式 2：云服务器分布式集群一键部署（适配 4核8G 服务器）

```bash
cp .env.example .env
# 国内阿里云服务器可在 .env 开启加速源与本地 ONNX OCR：
# APT_MIRROR=mirrors.cloud.aliyuncs.com  (或 mirrors.aliyun.com)
# PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple
# ENABLE_OCR=true

# 1. 轻享单容器模式（内置 FFmpeg + SQLite + 内存双队列）
docker compose --profile lite up -d --build

# 2. 生产分布式集群（PostgreSQL JSONB + Kafka KRaft + API 网关 + 独立快/慢 Worker + Kafka-UI）
docker compose --profile prod --profile ui up -d --build

# 3. 按需水平扩容视频重任务 Worker
docker compose --profile prod up -d --scale worker-heavy=2
```

### 方式 3：业务系统 3 行代码极速接入（Python / JS SDK）

在 Web 控制台「🔑 多租户接入 & 3行SDK」页签自助签发租户 API Key 后即可接入：

```python
from sdk.python.openguard_sdk import OpenGuardClient

og = OpenGuardClient("http://127.0.0.1:8000", api_key="og_live_xxx")
res = og.moderate_sync("测试评论内容")  # 先审后发，实测 5~18ms 返回
job = og.moderate_async({"video_url": "https://your-oss/clip.mp4"}, queue="audit.heavy")  # OSS 远程视频异步审完自动 Webhook 回调
```

---

## 插件扩展示例（15 行接入自定义检测器）

```python
from app.core.models import Asset, Modality, RiskHit
from app.detectors.base import BaseDetector

class MyCustomDetector(BaseDetector):
    name = "my_custom_l1"
    tier = "L1"

    def can_handle(self, asset: Asset) -> bool:
        return asset.modality == Modality.IMAGE

    async def detect(self, asset: Asset) -> list[RiskHit]:
        # 在此接入你的 ONNX / YOLO / 自定义安全模型
        return []
```

---

## 项目目录结构

```text
open-guard/
├── app/
│   ├── api/            # FastAPI 网关、动态多租户 API Key 鉴权与独立令牌桶限流、REST & /metrics 接口
│   ├── core/           # 资产树、AC自动机、6步抗对抗、dHash、TTL-LRU缓存、临时目录清理、Prometheus指标、Webhook、流水线
│   ├── unpackers/      # 全模态递归拆包 (JSON / 文本 / 防SSRF远程OSS URL / CSV / PDF / 图片GIF / 音频 / 视频去重 / OCR / ASR)
│   ├── detectors/      # L0 (AC词库 / 双层指纹黑库 / 域名) + L1 (轻量语义实体分类 / 图像二维码检测) + L2 (多模态 VLM)
│   ├── policies/       # 跨模态组合风控与场景阈值策略引擎
│   ├── demo/           # 自动化社区联动演示后端（/demo 发帖/评论/HMAC Webhook 自动上下架/流量回捞）
│   ├── mq/             # 队列抽象层 (InMemory 双队列 & Apache Kafka KRaft 含异组广播热同步)
│   ├── workers/        # 独立分布式 Worker 进程入口 (python -m app.workers.runner)
│   ├── storage/        # 仓储抽象层 (SQLite & PostgreSQL JSONB + psycopg_pool 连接池 + 租户与规则审计表)
│   └── web/            # 零构建 Web 审核工作台 (index.html) & 自动化社区演示页 (demo.html)
├── sdk/                # 极简 3 行接入客户端 SDK (Python & JavaScript/Node 18+ ESM)
├── eval/               # 120 条多场景标注评测集 (benchmark_dataset.jsonl)
├── configs/            # 合规示例规则配置 (rules.example.json)
├── examples/           # 演示脚本、L0 AC 压测、120 样本消融评测、云端端到端压测脚本
├── tests/              # 50 项单元与集成测试（覆盖 L0/L1/L2、分布式同步、SSRF、多租户 SDK 与 Webhook 闭环）
├── Dockerfile
└── docker-compose.yml  # 支持 --profile lite / prod / ui 与 --scale 水平扩容
```

## 运行测试

```bash
python -m unittest discover -s tests -v
```

## License

[MIT License](LICENSE)
