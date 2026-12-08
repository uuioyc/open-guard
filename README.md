# OpenGuard · 开源全模态内容安全审核平台

[![CI](https://github.com/uuioyc/open-guard/actions/workflows/ci.yml/badge.svg)](https://github.com/uuioyc/open-guard/actions/workflows/ci.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

> 无论输入是**纯文本、嵌套 JSON、图片、动图 GIF、音频还是视频**，自动递归拆包、多级漏斗风控、精准定位违规来源并打通人审数据飞轮的开源内容安全引擎。

---

## 核心特性

- **全模态自适应递归拆包（Universal Unpacker）**
  - 自动嗅探任意嵌套 JSON（含 JSON 套 JSON 字符串、Base64 Data URI、本地媒体路径、外链 URL）、纯文本 / Markdown、静态图 / GIF 动图拆帧、音频及视频（FFmpeg 抽帧 + 16kHz 音轨剥离）。
  - 保留完整血缘门牌号（如 `$.attachments[1].path#gif_frame[0]`、`$.poster#ocr`、`$.video#frame@4s`），精准定位违规证据。
- **跨模态接力 + 抗对抗清洗**
  - 文本去对抗（清除零宽字符、NFKC 全角转半角）；
  - 图片 **64 位感知哈希（dHash）+ 汉明距离**，专治黑产通过缩放、JPG 重压缩绕过 SHA-256 黑库；
  - 内置懒加载 **OCR（RapidOCR）** 与 **ASR（faster-whisper）** 拆包插件，自动把图片文字、视频字幕、语音内容接力送入同一套文本风控引擎。
- **L0 → L1 → L2 成本漏斗 + 跨模态融合策略**
  - **L0 极速拦截**：内置 **Aho-Corasick（AC 自动机）** + 白名单防误杀 + 双缓冲热重载，2 万词库单条扫描仅 `0.009ms`（实测比暴力循环提速 **113 倍**），高危命中直接短路，不花钱调大模型；
  - **L2 多模态视觉大模型（VLM）**：仅灰区或强制深审才触发，兼容 OpenAI / 通义千问 Qwen-VL / Gemini / 本地 Ollama，大图自动缩图转 JPEG Base64 省 Token；
  - **模型与策略解耦**：支持公域流（`public_feed`）/ 私信（`private_chat`）差异化阈值与跨模态组合加权（`PASS / THROTTLE / REVIEW / BLOCK`）。
- **生产级异步架构 & 可视化工作台**
  - 内置 **FastAPI** + **可视化 Web 审核台**（在线试审、资产树浏览、人工复审一键入指纹黑库回流飞轮、规则在线热更新）；
  - 支持本地零依赖模式（内存双队列 + SQLite）与生产分布式模式（**Apache Kafka KRaft** + **PostgreSQL JSONB** + **HMAC-SHA256 签名 Webhook 回调**）无缝切换；
  - **严格合规**：代码库零敏感词硬编码，规则全外置配置且 `.gitignore` 自动隔离本地私密词库。

---

## 系统架构

```mermaid
flowchart TD
    A["任意输入: 文本 / 嵌套JSON / 图片 / 动图 / 音频 / 视频"] --> B["FastAPI 网关 & 可视化工作台 (/)"]
    B -->|同步快审| C["全模态递归拆包引擎 (UnpackerEngine)"]
    B -->|异步重任务| MQ["Kafka KRaft (audit.fast / audit.heavy / audit.dlq)"]
    MQ --> C

    C -->|"JSON / 去对抗 / FFmpeg / OCR / ASR / dHash"| D["标准审核资产树 (Audit Asset Tree)"]
    D --> L0["L0 极速拦截层 (<1ms)<br/>AC自动机词库 / 白名单 / SHA256+dHash黑库 / 域名黑名单"]
    L0 -->|明确高危短路 / 安全放行| P["跨模态融合策略引擎 (Policy)"]
    L0 -->|灰区升级 / 流量阶梯深审| L2["L2 多模态大模型 (OpenAI Vision 兼容 VLM)"]
    L2 --> P

    P --> DB["PostgreSQL (JSONB) / SQLite"]
    P --> WH["Kafka audit.events 广播 & HMAC-SHA256 Webhook 回调"]
    P --> UI["L3 人工复审台 (Web UI)"]
    UI -->|一键入黑库 / 沉淀新词热重载| L0
```

---

## L0 性能压测（实测数据）

运行 `python examples/benchmark_l0.py`（20,000 条词库 × 500 条中文评论，纯 Python 环境）：

| 匹配算法 | 总耗时 | 单条平均耗时 | 提速倍率 |
| :--- | :---: | :---: | :---: |
| 暴力 `for` 循环 | `523.80 ms` | `1.048 ms` | `1.0x` |
| **AC 自动机 (`python_ac`)** | **`4.64 ms`** | **`0.0093 ms`** | **`113.0x`** |

---

## 快速开始

### 方式 1：本地零依赖极速启动（8G 笔记本秒跑）

```bash
# 1. 创建并激活环境（Python 3.11+）
conda create -n open-guard python=3.11 -y
conda activate open-guard

# 2. 安装项目依赖
pip install -e .

# 3. 启动服务（默认 SQLite + 内存快慢双队列，无需 Docker/Kafka）
uvicorn app.api.main:app --reload
```

打开浏览器即可体验：
- **可视化审核工作台**：`http://127.0.0.1:8000`
- **Swagger 交互接口文档**：`http://127.0.0.1:8000/docs`

*(可选：安装本地 CPU 版 OCR & ASR：`pip install -e ".[ai]"`)*

### 方式 2：云服务器 Docker 一键部署（适配 4核8G 服务器）

```bash
cp .env.example .env

# 轻享单容器模式（内置 FFmpeg + SQLite + 内存双队列，内存 < 500MB）
docker compose --profile lite up -d --build

# 生产完整模式（PostgreSQL JSONB + Apache Kafka KRaft 无 Zookeeper + API，总内存 < 3GB）
docker compose --profile prod up -d --build

# 生产完整模式 + Kafka 可视化管理后台（访问 :8080 实时查看 Topic / 分区 / 死信队列）
docker compose --profile prod --profile ui up -d --build
```

---

## 插件扩展示例（15 行接入自定义检测器）

所有拆包器（`BaseUnpacker`）、检测器（`BaseDetector`）、策略器（`BasePolicy`）均采用极简抽象接口：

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
│   ├── api/            # FastAPI 服务入口与 9 个核心 REST 接口
│   ├── core/           # 资产树模型、AC自动机、dHash感知哈希、Webhook签名、漏斗流水线
│   ├── unpackers/      # 全模态递归拆包插件 (JSON / 文本 / 图片GIF / 音频 / 视频 / OCR / ASR)
│   ├── detectors/      # L0 (AC词库 / 双层指纹黑库 / 域名) & L2 (多模态 VLM)
│   ├── policies/       # 跨模态组合风控与场景阈值策略引擎
│   ├── mq/             # 队列抽象层 (InMemory 双队列 & Apache Kafka KRaft 驱动)
│   ├── storage/        # 仓储抽象层 (SQLite & PostgreSQL JSONB 驱动)
│   └── web/            # 零构建现代化 Web 审核工作台
├── configs/            # 合规示例规则配置 (rules.example.json)
├── examples/           # 分步演示脚本与 AC 自动机压测脚本
├── tests/              # 全量单元测试与端到端 API / 数据飞轮测试
├── Dockerfile
└── docker-compose.yml  # 支持 --profile lite / prod / ui 一键切换
```

## 运行测试

```bash
python -m unittest discover -s tests -v
```

## License

[MIT License](LICENSE)
