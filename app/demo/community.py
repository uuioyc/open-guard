from __future__ import annotations

import os
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Any

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from app.core.models import Action
from app.core.pipeline import ModerationPipeline
from app.core.webhook import verify_webhook_signature
from app.mq import AuditJob, BaseTaskBroker, QueueName
from app.storage import BaseAuditRepository, TaskStatus
from app.storage.base import utc_now_iso

UPLOAD_CHUNK_BYTES = 1024 * 1024
HEAVY_SUFFIXES = {".mp4", ".mov", ".mkv", ".wav", ".mp3", ".gif"}

ACTION_TO_POST_STATUS = {
    "pass": "published",
    "throttle": "throttled",
    "review": "pending_review",
    "block": "taken_down",
}


class DemoComment(BaseModel):
    comment_id: str
    author: str
    content: str
    status: str  # published | pending_review
    action: str
    task_id: str
    stages: list[str] = Field(default_factory=list)
    latency_ms: float = 0.0
    summary: str = ""
    created_at: str


class DemoPost(BaseModel):
    post_id: str
    author: str
    title: str
    content: str
    media_name: str | None = None
    media_path: str | None = None
    scene: str = "public_feed"
    status: str = "auditing"  # auditing | published | throttled | pending_review | taken_down
    views: int = 128
    latest_task_id: str
    queue: str = "audit.fast"
    action: str | None = None
    risk_score: float | None = None
    stages: list[str] = Field(default_factory=list)
    summary: str = "内容已投递 Kafka 审核队列，等待自动化风控回调..."
    comments: list[DemoComment] = Field(default_factory=list)
    created_at: str
    updated_at: str


class DemoWebhookLog(BaseModel):
    event: str
    task_id: str
    post_id: str | None = None
    action: str
    risk_score: float | None = None
    stages: list[str] = Field(default_factory=list)
    summary: str = ""
    signature_verified: bool | None = None
    received_at: str


class CommentCreateRequest(BaseModel):
    author: str = Field(default="热心网友", max_length=40)
    content: str = Field(..., min_length=1, max_length=1000)


class DemoCommunityStore:
    """模拟上游业务社区（如短视频/图文发帖与评论系统）的状态与 Webhook 回调日志存储。"""

    def __init__(self, max_posts: int = 50, max_events: int = 60) -> None:
        self.posts: dict[str, DemoPost] = {}
        self.post_order: deque[str] = deque(maxlen=max_posts)
        self.task_to_post: dict[str, str] = {}
        self.webhook_events: deque[DemoWebhookLog] = deque(maxlen=max_events)

    def add_post(self, post: DemoPost) -> None:
        self.posts[post.post_id] = post
        self.post_order.appendleft(post.post_id)
        self.task_to_post[post.latest_task_id] = post.post_id

    def bind_task(self, task_id: str, post_id: str) -> None:
        self.task_to_post[task_id] = post_id

    def list_posts(self) -> list[DemoPost]:
        return [self.posts[pid] for pid in self.post_order if pid in self.posts]

    def reset(self) -> None:
        self.posts.clear()
        self.post_order.clear()
        self.task_to_post.clear()
        self.webhook_events.clear()


def _resolve_callback_url(request: Request, explicit_url: str | None = None) -> str:
    if explicit_url:
        return explicit_url
    env_url = os.getenv("OPENGUARD_DEMO_CALLBACK_URL", "").strip()
    if env_url:
        return env_url
    return f"{str(request.base_url).rstrip('/')}/demo/api/webhook"


def create_demo_router(
    pipeline: ModerationPipeline,
    repo: BaseAuditRepository,
    broker: BaseTaskBroker,
    work_dir: Path,
    webhook_secret: str | None = None,
    callback_url_override: str | None = None,
) -> tuple[APIRouter, DemoCommunityStore]:
    """
    模拟上游业务社区路由（挂载于 /demo 与 /demo/api/*）：
    真实演示「发评论先审后发（同步 <15ms）」+「发图文/视频先收后审（Kafka + 签名 Webhook 自动上下架）」
    +「流量破 10 万自动触发 L2 深审回捞」+「人审复判二次回调自动恢复/下架」全流程闭环。
    """
    store = DemoCommunityStore()
    router = APIRouter(tags=["Automation Demo"])

    @router.get("/demo", response_class=HTMLResponse, include_in_schema=False)
    async def demo_page() -> HTMLResponse:
        html_file = Path(__file__).resolve().parents[1] / "web" / "demo.html"
        if not html_file.is_file():
            return HTMLResponse("<h1>OpenGuard Automation Demo not found</h1>", status_code=404)
        return HTMLResponse(html_file.read_text(encoding="utf-8"))

    @router.get("/demo/api/state")
    async def get_demo_state() -> dict[str, Any]:
        return {
            "posts": [p.model_dump() for p in store.list_posts()],
            "webhook_events": [e.model_dump() for e in store.webhook_events],
            "webhook_hmac_enabled": bool(webhook_secret),
        }

    @router.post("/demo/api/reset")
    async def reset_demo_state() -> dict[str, bool]:
        store.reset()
        return {"ok": True}

    @router.post("/demo/api/posts", status_code=202)
    async def publish_post(
        request: Request,
        author: str = Form("创作者小王"),
        title: str = Form(""),
        content: str = Form(""),
        scene: str = Form("public_feed"),
        force_deep: bool = Form(False),
        file: UploadFile | None = File(None),
    ) -> dict[str, Any]:
        if not title.strip() and not content.strip() and file is None:
            raise HTTPException(status_code=400, detail="请至少填写正文内容或上传一张图片/视频")

        post_id = f"post_{uuid.uuid4().hex[:8]}"
        task_id = uuid.uuid4().hex[:16]
        now = utc_now_iso()

        media_name: str | None = None
        media_path: str | None = None
        queue_name: QueueName = "audit.fast"

        if file is not None and file.filename:
            safe_name = Path(file.filename).name
            upload_dir = work_dir / f"demo_{post_id}"
            upload_dir.mkdir(parents=True, exist_ok=True)
            saved_path = upload_dir / safe_name
            with open(saved_path, "wb") as out:
                while chunk := await file.read(UPLOAD_CHUNK_BYTES):
                    out.write(chunk)
            await file.close()
            media_name = safe_name
            media_path = str(saved_path)
            if saved_path.suffix.lower() in HEAVY_SUFFIXES:
                queue_name = "audit.heavy"

        payload: dict[str, Any] = {
            "author": author.strip() or "创作者",
            "title": title.strip(),
            "content": content.strip(),
        }
        if media_path:
            payload["attachment"] = media_path

        cb_url = _resolve_callback_url(request, callback_url_override)

        post = DemoPost(
            post_id=post_id,
            author=payload["author"],
            title=payload["title"] or (media_name or "无标题动态"),
            content=payload["content"],
            media_name=media_name,
            media_path=media_path,
            scene=scene,
            status="auditing",
            latest_task_id=task_id,
            queue=queue_name,
            created_at=now,
            updated_at=now,
        )
        store.add_post(post)

        await repo.create_task(
            task_id=task_id,
            queue=queue_name,
            scene=scene,
            status=TaskStatus.PENDING,
            callback_url=cb_url,
        )
        await broker.publish(
            AuditJob(
                task_id=task_id,
                queue=queue_name,
                payload=payload,
                scene=scene,
                force_deep=force_deep,
                callback_url=cb_url,
            )
        )
        return {"post": post.model_dump(), "task_id": task_id, "queue": queue_name}

    @router.post("/demo/api/posts/{post_id}/comments")
    async def publish_comment(post_id: str, req: CommentCreateRequest) -> dict[str, Any]:
        """发表评论：调用 OpenGuard 同步快审接口（先审后发，毫秒级强拦截）。"""
        post = store.posts.get(post_id)
        if not post:
            raise HTTPException(status_code=404, detail=f"帖子不存在: {post_id}")

        task_id = uuid.uuid4().hex[:16]
        t0 = time.perf_counter()
        report = await pipeline.moderate(
            payload={"post_id": post_id, "author": req.author, "comment": req.content},
            work_dir=work_dir / task_id,
            scene="public_feed",
            force_deep=False,
        )
        await repo.save_completed_task(
            task_id=task_id,
            queue="sync_comment",
            scene="public_feed",
            report=report,
            rules_version=pipeline.rules_version,
        )
        latency_ms = round((time.perf_counter() - t0) * 1000, 1)

        if report.action == Action.BLOCK:
            return {
                "accepted": False,
                "action": report.action.value,
                "task_id": task_id,
                "stages": report.stages_executed,
                "risk_score": report.risk_score,
                "latency_ms": latency_ms,
                "summary": report.summary,
                "hits": [h.model_dump() for h in report.hits],
            }

        comment = DemoComment(
            comment_id=f"cmt_{uuid.uuid4().hex[:8]}",
            author=req.author.strip() or "网友",
            content=req.content.strip(),
            status="published" if report.action == Action.PASS else "pending_review",
            action=report.action.value,
            task_id=task_id,
            stages=list(report.stages_executed),
            latency_ms=latency_ms,
            summary=report.summary,
            created_at=utc_now_iso(),
        )
        post.comments.append(comment)
        post.updated_at = utc_now_iso()
        return {
            "accepted": True,
            "action": report.action.value,
            "comment": comment.model_dump(),
            "latency_ms": latency_ms,
        }

    @router.post("/demo/api/posts/{post_id}/viral-reaudit", status_code=202)
    async def trigger_viral_reaudit(post_id: str, request: Request) -> dict[str, Any]:
        """模拟抖音/小红书“流量阶梯回捞”：帖子播放量破 10 万时自动触发 force_deep=True L2 深审！"""
        post = store.posts.get(post_id)
        if not post:
            raise HTTPException(status_code=404, detail=f"帖子不存在: {post_id}")

        task_id = uuid.uuid4().hex[:16]
        cb_url = _resolve_callback_url(request, callback_url_override)
        queue_name: QueueName = (
            "audit.heavy"
            if post.media_path and Path(post.media_path).suffix.lower() in HEAVY_SUFFIXES
            else "audit.fast"
        )
        payload: dict[str, Any] = {
            "author": post.author,
            "title": post.title,
            "content": post.content,
        }
        if post.media_path:
            payload["attachment"] = post.media_path

        post.views += 100000
        post.latest_task_id = task_id
        post.status = "auditing"
        post.summary = "🚀 播放量突破 10 万，已自动触发流量阶梯 L2 深度回捞复审..."
        post.updated_at = utc_now_iso()
        store.bind_task(task_id, post_id)

        await repo.create_task(
            task_id=task_id,
            queue=queue_name,
            scene=post.scene,
            status=TaskStatus.PENDING,
            callback_url=cb_url,
        )
        await broker.publish(
            AuditJob(
                task_id=task_id,
                queue=queue_name,
                payload=payload,
                scene=post.scene,
                force_deep=True,
                callback_url=cb_url,
            )
        )
        return {"post_id": post_id, "task_id": task_id, "views": post.views, "force_deep": True}

    @router.post("/demo/api/webhook")
    async def receive_webhook(request: Request) -> dict[str, Any]:
        """
        业务侧 Webhook 回调接收端：
        1. 校验 X-OpenGuard-Signature (HMAC-SHA256) 防伪造
        2. 根据 audit.completed / audit.reviewed 动作自动执行上架 / 限流 / 挂起人审 / 自动下架
        """
        raw_body = await request.body()
        sig_verified: bool | None = None
        if webhook_secret:
            sig = request.headers.get("X-OpenGuard-Signature", "")
            sig_verified = verify_webhook_signature(raw_body, webhook_secret, sig)
            if not sig_verified:
                raise HTTPException(status_code=401, detail="Webhook HMAC-SHA256 签名校验失败")

        data = await request.json()
        task_id = str(data.get("task_id", ""))
        event_name = str(data.get("event", "audit.completed"))
        action = str(data.get("action", "pass")).lower()
        summary = str(data.get("summary", ""))
        stages = list(data.get("stages_executed", []))
        risk_score = data.get("risk_score")

        post_id = store.task_to_post.get(task_id)
        if post_id and post_id in store.posts:
            post = store.posts[post_id]
            post.status = ACTION_TO_POST_STATUS.get(action, "published")
            post.action = action
            if risk_score is not None:
                post.risk_score = float(risk_score)
            if stages:
                post.stages = stages
            post.summary = summary
            post.updated_at = utc_now_iso()

        store.webhook_events.appendleft(
            DemoWebhookLog(
                event=event_name,
                task_id=task_id,
                post_id=post_id,
                action=action,
                risk_score=float(risk_score) if risk_score is not None else None,
                stages=stages,
                summary=summary,
                signature_verified=sig_verified,
                received_at=utc_now_iso(),
            )
        )
        return {"ok": True, "post_id": post_id, "applied_status": ACTION_TO_POST_STATUS.get(action)}

    return router, store
