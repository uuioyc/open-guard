from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from app.core.models import Action, ModerationReport
from app.mq.broker import QueueName
from app.storage.repository import TaskStatus


class ModerateRequest(BaseModel):
    """通用审核请求体：payload 可以是任意纯文本、嵌套 JSON、列表或文件路径。"""

    payload: Any = Field(
        ...,
        examples=[{"title": "分享日常", "comment": "今天天气真好"}],
    )
    scene: str = Field(default="public_feed", description="业务场景：public_feed / private_chat")
    force_deep: bool = Field(default=False, description="是否强制触发 L2 深度审核（如流量阶梯复审）")


class AsyncModerateRequest(ModerateRequest):
    queue: QueueName = Field(
        default="audit.fast",
        description="队列选择：文本/小JSON 走 audit.fast，音视频大任务走 audit.heavy",
    )
    callback_url: str | None = Field(
        default=None,
        description="可选：审核完成后异步 POST 通知业务方的 Webhook 回调地址",
    )


class SyncModerateResponse(BaseModel):
    task_id: str
    rules_version: str
    report: ModerationReport


class AsyncTaskSubmittedResponse(BaseModel):
    task_id: str
    status: TaskStatus
    queue: str


class RulesReloadResponse(BaseModel):
    ok: bool = True
    rules_version: str
    keyword_count: int
    whitelist_count: int
    blocked_domain_count: int


class HealthResponse(BaseModel):
    status: str = "ok"
    rules_version: str
    dlq_count: int


class ReviewDecisionRequest(BaseModel):
    """人工复审裁决请求（支持一键把媒体指纹/新词条回流到 L0 黑库，打通数据飞轮）。"""

    decision: Action = Field(..., description="最终裁决：pass / throttle / block")
    reviewer_note: str = Field(default="人工复审确认", description="审核员备注")
    add_media_to_blacklist: bool = Field(
        default=False,
        description="是否把该任务中的图片/音视频 SHA-256 和 dHash 自动加入 L0 黑库并热生效",
    )
    add_keyword: str | None = Field(
        default=None,
        description="可选：顺手沉淀一个新违禁词到 L0 词库并热生效",
    )


class ReviewDecisionResponse(BaseModel):
    task_id: str
    final_action: Action
    summary: str
    added_hashes: int = 0
    added_dhashes: int = 0
    added_keyword: str | None = None
    rules_version: str
