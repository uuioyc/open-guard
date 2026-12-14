# OpenGuard · 开源全模态内容安全审核平台

[![CI](https://github.com/uuioyc/open-guard/actions/workflows/ci.yml/badge.svg)](https://github.com/uuioyc/open-guard/actions/workflows/ci.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

> 无论输入是**纯文本、嵌套 JSON、CSV 表格、PDF 文档、图片、动图 GIF、音频还是视频**，自动递归拆包、多级漏斗风控、分布式 Kafka 水平扩容、精准定位违规来源并打通人审数据飞轮的开源内容安全平台。

---

## 核心特性（v0.2.0）

- **全模态自适应递归拆包（Universal Unpacker）**
  - 自动嗅探任意嵌套 JSON（含 JSON 套 JSON 字符串、Base64 Data URI、本地媒体路径、外链 URL）、纯文本 / Markdown、**CSV/TSV 表格**、**PDF 按页拆字/渲染图**、静态图 / GIF 动图拆帧、音频及视频（FFmpeg 抽帧 + 16kHz 音轨剥离）。
  - **视频相邻帧 `dHash` 智能去重**：自动跳过录屏/PPT 静止重复帧，省掉 50%~80% 的 OCR 与视觉模型算力。
  - 保留完整血缘门牌号（如 `$.attachments[1].path#gif_frame[0]`、`$#row[1].comment`、`$#page[2]#image#ocr`、`$.video#frame@4s`），精准定位违规证据。
- **跨模态接力 + 深度抗对抗清洗**
  - **6 步文本抗对抗流水线**：URL 占位保护（绝不破坏正常网址）+ 去零宽字符 + NFKC 全角/圈字转换 + 汉字间干扰符/空格剥离 + 常见引流谐音/Emoji 暗语规范化（如 `➕🛰️` → `加微信`）；
  - 图片 **64 位感知哈希（dHash）+ 汉明距离**，专治黑产通过缩放、JPG 重压缩绕过 SHA-256 黑库；
  - 内置懒加载 **OCR（RapidOCR）** 与 **ASR（faster-whisper）** 拆包插件，自动把图片文字、PDF 扫描件、视频字幕和语音内容接力送入同一套文本风控引擎。
- **CACHE → L0 → L1 → L2 四级成本漏斗 + 跨模态融合策略**
  - **SHA-256 幂等结果缓存（TTL + LRU）**：热点图文/视频第 2 次起 `1ms` 缓存直出，缓存键绑定 `rules_version`，规则一热更新自动失效；
  - **L0 极速拦截**：内置 **Aho-Corasick（AC 自动机）** + 白名单防误杀 + 双缓冲热重载，2 万词库单条扫描仅 `0.009ms`（实测比暴力循环提速 **113 倍**），高危命中直接短路，不花钱调大模型；
  - **L2 多模态视觉大模型（VLM）**：仅灰区或强制深审才触发，兼容 OpenAI / 通义千问 Qwen-VL / Gemini / 本地 Ollama，大图自动缩图转 JPEG Base64 省 Token；
  - **模型与策略解耦**：支持公域流（`public_feed`）/ 私信（`private_chat`）差异化阈值与跨模态组合加权（`PASS / THROTTLE / REVIEW / BLOCK`）。
- **真分布式集群 & 生产风控网关**
  - **API 网关与独立 Worker 物理拆服**：`api-prod`（纯网关）+ `worker-fast`（快车道 `audit.fast`）+ `worker-heavy`（音视频重任务 `audit.heavy`），支持 `--scale worker-heavy=2` 水平扩容；
  - **规则持久化 + Kafka 异组广播全集群热同步**：规则与黑库落 **PostgreSQL (`JSONB`)** 并保留变更审计历史（`GET /api/v1/rules/history`），变更时自动向 `audit.rules.sync` 广播，所有独立 Worker 毫秒级同步重载；
  - **网关安全与可观测性**：多租户 API Key 鉴权（`X-API-Key` / `Bearer`）+ 租户隔离令牌桶限流（`429` + `Retry-After`）+ HMAC-SHA256 签名 Webhook 回调 + 标准 **Prometheus `/metrics`** 指标端点（QPS、P50/P95/P99 延迟、缓存命中率、L2 成本节省率）；
  - **可视化 Web 工作台**：开箱即用的在线试审台、资产树浏览、人工复审一键入指纹黑库飞轮、规则在线热更新。

---

## 系统架构

```mermaid
flowchart TD
    A["任意输入: 文本 / 嵌套JSON / CSV / PDF / 图片 / 动图 / 音频 / 视频"] --> GW["FastAPI 网关 (API Key鉴权 + 令牌桶限流 + Web台)"]
    GW -->|同步快审| CACHE["SHA-256 幂等缓存 (TTL+LRU · 绑定规则版本)"]
    GW -->|异步投递| K1["Kafka KRaft: audit.fast / audit.heavy / audit.dlq"]
    K1 --> WF["独立 Worker-Fast (可水平扩容)"]
    K1 --> WHV["独立 Worker-Heavy (音视频物理隔离)"]
    WF & WHV --> CACHE

    CACHE -->|未命中| U["全模态递归拆包引擎<br/>JSON / 6步抗对抗 / CSV / PDF / FFmpeg去重抽帧 / OCR / ASR / dHash"]
    U --> D["标准审核资产树 (Audit Asset Tree)"]
    D --> L0["L0 极速拦截层 (<1ms)<br/>AC自动机词库 / 白名单 / SHA256+dHash黑库 / 域名黑名单"]
    L0 -->|明确高危短路 / 安全放行| P["跨模态融合策略引擎 (Policy)"]
    L0 -->|灰区升级 / 流量阶梯深审| L2["L2 多模态大模型 (OpenAI Vision 兼容 VLM)"]
    L2 --> P

    P --> DB["PostgreSQL (JSONB 报告 & 规则审计表) / SQLite"]
    P --> EV["Kafka audit.events 广播 & HMAC-SHA256 Webhook 回调"]
    P --> PROM["Prometheus /metrics (P99延迟 / 缓存命中率 / L2省钱率)"]
    P --> UI["L3 人工复审台 (Web UI)"]
    UI -->|落库 + Kafka audit.rules.sync 异组广播全集群热同步| L0
```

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
- **可视化审核工作台**：`http://127.0.0.1:8000`
- **Swagger 交互文档**：`http://127.0.0.1:8000/docs`
- **Prometheus 监控指标**：`http://127.0.0.1:8000/metrics`

*(可选安装本地 AI 与 PDF 支持：`pip install -e ".[ai,docs]"`)*

### 方式 2：云服务器分布式集群一键部署（适配 4核8G 服务器）

```bash
cp .env.example .env
# 国内阿里云服务器可在 .env 开启加速源：
# APT_MIRROR=mirrors.cloud.aliyuncs.com  (或 mirrors.aliyun.com)
# PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple

# 1. 轻享单容器模式（内置 FFmpeg + SQLite + 内存双队列）
docker compose --profile lite up -d --build

# 2. 生产分布式集群（PostgreSQL JSONB + Kafka KRaft + API 网关 + 独立快/慢 Worker + Kafka-UI）
docker compose --profile prod --profile ui up -d --build

# 3. 按需水平扩容视频重任务 Worker
docker compose --profile prod up -d --scale worker-heavy=2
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
│   ├── api/            # FastAPI 网关、多租户鉴权与令牌桶限流、核心 REST & /metrics 接口
│   ├── core/           # 资产树模型、AC自动机、6步抗对抗、dHash、TTL-LRU缓存、Prometheus指标、Webhook、流水线
│   ├── unpackers/      # 全模态递归拆包插件 (JSON / 文本 / CSV / PDF / 图片GIF / 音频 / 视频去重 / OCR / ASR)
│   ├── detectors/      # L0 (AC词库 / 双层指纹黑库 / 域名) & L2 (多模态 VLM)
│   ├── policies/       # 跨模态组合风控与场景阈值策略引擎
│   ├── mq/             # 队列抽象层 (InMemory 双队列 & Apache Kafka KRaft 含异组广播热同步)
│   ├── workers/        # 独立分布式 Worker 进程入口 (python -m app.workers.runner)
│   ├── storage/        # 仓储抽象层 (SQLite & PostgreSQL JSONB 含规则审计历史)
│   └── web/            # 零构建现代化 Web 审核工作台
├── configs/            # 合规示例规则配置 (rules.example.json)
├── examples/           # 分步演示脚本与 AC 自动机压测脚本
├── tests/              # 全量单元测试、API、分布式同步与数据飞轮测试
├── Dockerfile
└── docker-compose.yml  # 支持 --profile lite / prod / ui 与 --scale 水平扩容
```

## 运行测试

```bash
python -m unittest discover -s tests -v
```

## License

[MIT License](LICENSE)
