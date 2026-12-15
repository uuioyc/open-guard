from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import re
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from PIL import Image

from app.core.models import Asset, Modality, RiskHit
from app.detectors.base import BaseDetector

JSON_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)


def encode_image_for_vlm(file_path: str, max_side: int = 1024, quality: int = 80) -> str:
    """
    为视觉大模型（VLM）准备图片 Data URI：
    自动把高分辨率大图等比缩放到长边 <= 1024px 并转 JPEG，
    既保证清晰度（文字/二维码/物体都看得清），又能省掉 60%~80% 的视觉 Token 费用！
    """
    with Image.open(file_path) as img:
        rgb = img.convert("RGB")
        rgb.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        rgb.save(buf, format="JPEG", quality=quality)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/jpeg;base64,{b64}"


def encode_audio_for_vlm(file_path: str, max_bytes: int = 8 * 1024 * 1024) -> tuple[str, str]:
    """为全模态大模型（如 qwen3.8-omni-flash）编码音频为 Data URI + 格式名。"""
    p = Path(file_path)
    raw = p.read_bytes()
    if len(raw) > max_bytes:
        raw = raw[:max_bytes]
    ext = p.suffix.lower().lstrip(".")
    fmt = ext if ext in {"wav", "mp3", "m4a", "flac", "ogg", "aac"} else "wav"
    mime = "audio/mpeg" if fmt == "mp3" else f"audio/{fmt}"
    b64 = base64.b64encode(raw).decode("ascii")
    return f"data:{mime};base64,{b64}", fmt


def parse_llm_json(raw_content: str) -> dict[str, Any]:
    """容错解析模型返回的 JSON（自动剥离代码块围栏及前后多余解释文字）。"""
    cleaned = JSON_FENCE_RE.sub("", raw_content.strip()).strip()
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start != -1 and end > start:
            return json.loads(cleaned[start : end + 1])
        raise


class OpenAICompatL2Detector(BaseDetector):
    """
    L2 级多模态视觉 + 文本大模型精判检测器（兼容 OpenAI / 通义千问 Qwen-VL / Gemini / Ollama）：
    - 遇到 TEXT 节点：走文本语义精判
    - 遇到 IMAGE 节点（含视频抽帧、GIF 帧）：自动压缩转 Base64，调用多模态 VLM 直接看图审核！
    """

    name = "l2_openai_vlm"
    tier = "L2"

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str | None = None,
        timeout_sec: float = 20.0,
        max_image_side: int = 1024,
    ) -> None:
        self.api_key = api_key or os.getenv("OPENGUARD_LLM_API_KEY")
        self.base_url = (
            base_url or os.getenv("OPENGUARD_LLM_BASE_URL", "https://api.openai.com/v1")
        ).rstrip("/")
        self.model = model or os.getenv("OPENGUARD_LLM_MODEL", "gpt-4o-mini")
        self.timeout_sec = timeout_sec
        self.max_image_side = max_image_side

    def can_handle(self, asset: Asset) -> bool:
        if not self.api_key:
            return False
        if asset.modality == Modality.TEXT and bool(asset.normalized_text):
            return True
        if asset.modality in {Modality.IMAGE, Modality.AUDIO} and bool(asset.file_path):
            return True
        return False

    def build_messages(self, asset: Asset) -> list[dict[str, Any]]:
        """构造标准 OpenAI Vision / Audio / Chat 请求体（抽成独立方法方便单测与扩展）。"""
        system_prompt = (
            "你是内容安全审核专家。请判断用户提交的文本、图片或音频是否存在违规风险"
            "（涉黄、暴恐、诈骗、刷单兼职、站外导流微信号/二维码/联系方式、违禁品等）。"
            '严格只返回一个 JSON 对象：{"is_violation": true/false, '
            '"category": "ads/fraud/porn/violence/safe", "score": 0.0到1.0, "reason": "简短中文原因"}'
        )

        if asset.modality == Modality.IMAGE and asset.file_path:
            data_uri = encode_image_for_vlm(asset.file_path, max_side=self.max_image_side)
            user_content: Any = [
                {"type": "text", "text": "请审核这张图片是否存在内容安全或导流违规风险，并按 JSON 返回。"},
                {"type": "image_url", "image_url": {"url": data_uri}},
            ]
        elif asset.modality == Modality.AUDIO and asset.file_path:
            audio_uri, audio_fmt = encode_audio_for_vlm(asset.file_path)
            user_content = [
                {"type": "input_audio", "input_audio": {"data": audio_uri, "format": audio_fmt}},
                {"type": "text", "text": "请听取这段音频并判断其中说话内容是否存在诈骗、刷单、站外导流或违规风险，按 JSON 返回。"},
            ]
        else:
            user_content = asset.normalized_text or asset.text or ""

        return [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ]

    async def detect(self, asset: Asset) -> list[RiskHit]:
        if not self.api_key:
            return []
        if asset.modality in {Modality.IMAGE, Modality.AUDIO} and (
            not asset.file_path or not Path(asset.file_path).is_file()
        ):
            return []

        result = await asyncio.to_thread(self._call_llm_sync, asset)
        if not result or not result.get("is_violation"):
            return []

        return [
            RiskHit(
                detector=self.name,
                tier=self.tier,
                asset_id=asset.asset_id,
                source_path=asset.source_path,
                category=str(result.get("category", "vlm_flagged")),
                score=max(0.0, min(1.0, float(result.get("score", 0.85)))),
                reason=str(result.get("reason", "L2 多模态大模型判定存在违规风险")),
            )
        ]

    def _post_chat_completions(self, payload: dict[str, Any]) -> dict[str, Any]:
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url=f"{self.base_url}/chat/completions",
            data=body,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _call_llm_sync(self, asset: Asset) -> dict[str, Any] | None:
        messages = self.build_messages(asset)
        payload: dict[str, Any] = {
            "model": self.model,
            "temperature": 0,
            "response_format": {"type": "json_object"},
            "messages": messages,
        }
        try:
            data = self._post_chat_completions(payload)
        except urllib.error.HTTPError as exc:
            if exc.code == 400 and "response_format" in payload:
                # 部分多模态 VLM 端点不支持 response_format=json_object，自动降级重试
                payload.pop("response_format", None)
                data = self._post_chat_completions(payload)
            else:
                raise
        content = data["choices"][0]["message"]["content"]
        return parse_llm_json(content)


class MockL2Detector(BaseDetector):
    """本地学习/测试专用 Mock L2 大模型检测器（零 API 费用演示灰区升级流程）。"""

    name = "l2_mock_llm"
    tier = "L2"

    def can_handle(self, asset: Asset) -> bool:
        return asset.modality == Modality.TEXT and bool(asset.normalized_text)

    async def detect(self, asset: Asset) -> list[RiskHit]:
        text = (asset.normalized_text or "").lower()
        if ("微信" in text or "vx:" in text) and any(
            k in text for k in ("私聊", "领取", "加", "123", "联系")
        ):
            return [
                RiskHit(
                    detector=self.name,
                    tier=self.tier,
                    asset_id=asset.asset_id,
                    source_path=asset.source_path,
                    category="ads_external_traffic",
                    score=0.86,
                    reason="L2 语义复判：确认存在站外导流留联系方式意图",
                )
            ]
        return []
