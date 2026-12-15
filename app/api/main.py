from __future__ import annotations

import secrets
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse

from app.api.schemas import (
    AsyncModerateRequest,
    AsyncTaskSubmittedResponse,
    HealthResponse,
    ModerateRequest,
    ReviewDecisionRequest,
    ReviewDecisionResponse,
    RulesReloadResponse,
    SyncModerateResponse,
    TenantCreatedResponse,
    TenantCreateRequest,
    TenantPublicResponse,
    mask_api_key,
)
from app.api.security import ApiKeyAuthGuard, TokenBucketRateLimiter
from app.core.cleanup import cleanup_stale_work_dirs
from app.core.config import AppSettings
from app.core.models import Action, Modality
from app.core.pipeline import ModerationPipeline, create_pipeline_from_file
from app.core.rules import KeywordRule, RulesConfig
from app.core.webhook import WebhookNotifier
from app.demo import create_demo_router
from app.mq import AuditJob, BaseTaskBroker, QueueName, create_broker
from app.storage import (
    AuditTaskRecord,
    BaseAuditRepository,
    RuleHistoryEntry,
    TaskStatus,
    TenantRecord,
    create_repository,
)
from app.storage.base import utc_now_iso
from app.unpackers import create_default_engine
from app.workers import AuditJobProcessor

UPLOAD_CHUNK_BYTES = 1024 * 1024  # 每次流式读取 1MB，防止大视频撑爆内存


def create_app(
    settings: AppSettings | None = None,
    rules_path: Path | str | None = None,
    db_path: Path | str | None = None,
    work_dir: Path | str | None = None,
    use_mock_l2: bool | None = None,
    webhook_notifier: WebhookNotifier | None = None,
) -> FastAPI:
    """
    FastAPI 应用工厂函数：
    - 默认读取环境变量（AppSettings.from_env()），自动装配 SQLite/PostgreSQL 与 内存/Redis MQ
    - 也允许在单元测试中显式传入临时路径覆盖
    """
    cfg = settings or AppSettings.from_env()
    effective_rules = Path(rules_path) if rules_path is not None else cfg.rules_path
    effective_db_url = f"sqlite:///{db_path}" if db_path is not None else cfg.database_url
    effective_work = Path(work_dir) if work_dir is not None else cfg.work_dir
    effective_mock_l2 = cfg.use_mock_l2 if use_mock_l2 is None else use_mock_l2

    repo: BaseAuditRepository = create_repository(effective_db_url)
    broker: BaseTaskBroker = create_broker(
        backend=cfg.broker_backend,
        kafka_bootstrap_servers=cfg.kafka_bootstrap_servers,
    )
    unpacker_engine = create_default_engine(
        enable_remote_fetch=cfg.enable_remote_fetch,
        remote_max_bytes=cfg.remote_max_mb * 1024 * 1024,
        remote_allow_private=cfg.remote_allow_private,
    )
    pipeline: ModerationPipeline = create_pipeline_from_file(
        rules_path=effective_rules,
        use_mock_l2=effective_mock_l2,
        unpacker_engine=unpacker_engine,
    )
    notifier = webhook_notifier or WebhookNotifier(secret=cfg.webhook_secret)
    processor = AuditJobProcessor(
        pipeline=pipeline,
        repo=repo,
        broker=broker,
        work_dir=effective_work,
        notifier=notifier,
        cleanup_work_dir=cfg.cleanup_work_dir,
    )

    tenant_registry: dict[str, TenantRecord] = {}
    auth_guard = ApiKeyAuthGuard(cfg.api_keys)
    rate_limiter = TokenBucketRateLimiter(
        rate_per_sec=cfg.rate_limit_rps, burst=cfg.rate_limit_burst
    )

    def _activate_tenant(tenant: TenantRecord) -> None:
        tenant_registry[tenant.tenant_id] = tenant
        if tenant.enabled:
            auth_guard.register_key(tenant.api_key, tenant.tenant_id)
            if tenant.rate_limit_rps > 0:
                rate_limiter.set_override(
                    f"tenant:{tenant.tenant_id}",
                    tenant.rate_limit_rps,
                    tenant.rate_limit_burst,
                )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        effective_work.mkdir(parents=True, exist_ok=True)
        if cfg.cleanup_work_dir:
            cleanup_stale_work_dirs(effective_work)
        await repo.init_db()
        # 启动时恢复所有持久化的多租户密钥与独立限流配置
        for t in await repo.list_tenants():
            _activate_tenant(t)
        # 启动时优先从数据库恢复最新持久化的规则与黑库；首次启动则用本地规则文件初始化入库
        stored_rules = await repo.get_latest_rules()
        if stored_rules is not None:
            pipeline.reload_rules(stored_rules)
        else:
            await repo.save_rules(pipeline.current_rules, updated_by="bootstrap")

        # 分布式生产模式下可设 OPENGUARD_ENABLE_EMBEDDED_WORKER=false，由独立 worker 容器专职消费 Kafka
        if cfg.enable_embedded_worker:
            await broker.start(processor.handle)
        yield
        await broker.stop()
        await repo.close()

    app = FastAPI(
        title="OpenGuard 内容安全审核平台",
        description="开源全模态内容安全引擎（递归拆包 + CACHE/L0/L1/L2/L3 五层漏斗 + Kafka 分布式集群 + 多租户 3 行 SDK）",
        version="0.3.0",
        lifespan=lifespan,
    )

    app.state.settings = cfg
    app.state.pipeline = pipeline
    app.state.repo = repo
    app.state.broker = broker

    app.state.auth_guard = auth_guard
    app.state.rate_limiter = rate_limiter
    app.state.tenants = tenant_registry

    @app.middleware("http")
    async def security_and_rate_limit_middleware(request: Request, call_next):
        """
        网关安全中间件（仅保护 /api/v1/* 业务接口，放行 /health、/ 工作台、/docs）：
        1. 多租户 API Key 鉴权（支持 X-API-Key 或 Authorization: Bearer <key>）
        2. 按租户（或客户端 IP）独立分桶的令牌桶限流（超限返回 429 + Retry-After）
        """
        if not request.url.path.startswith("/api/v1/"):
            return await call_next(request)

        # 1. 提取并校验 API Key
        raw_key = request.headers.get("X-API-Key")
        if not raw_key:
            auth_header = request.headers.get("Authorization", "")
            if auth_header.lower().startswith("bearer "):
                raw_key = auth_header[7:].strip()

        tenant_id = auth_guard.authenticate(raw_key)
        if tenant_id is None:
            pipeline.metrics.record_auth_rejected()
            return JSONResponse(
                status_code=401,
                content={"detail": "未授权：请提供有效的 X-API-Key 或 Bearer Token"},
            )

        # 2. 按租户（匿名访问时按客户端 IP）执行令牌桶限流
        bucket_key = (
            f"tenant:{tenant_id}"
            if tenant_id != "anonymous"
            else f"ip:{request.client.host if request.client else 'unknown'}"
        )
        allowed, remaining, retry_after = rate_limiter.allow(bucket_key)
        if not allowed:
            pipeline.metrics.record_rate_limited()
            return JSONResponse(
                status_code=429,
                content={"detail": f"请求过于频繁，触发限流（请 {retry_after}s 后重试）"},
                headers={
                    "Retry-After": str(retry_after),
                    "X-RateLimit-Remaining": "0",
                    "X-Tenant-Id": tenant_id,
                },
            )

        request.state.tenant_id = tenant_id
        request.state.tenant = tenant_registry.get(tenant_id)
        response = await call_next(request)
        response.headers["X-Tenant-Id"] = tenant_id
        if rate_limiter.enabled:
            response.headers["X-RateLimit-Remaining"] = str(remaining)
        return response

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    async def web_console() -> HTMLResponse:
        """可视化 Web 审核工作台入口（浏览器直接打开 http://127.0.0.1:8000/）。"""
        html_file = Path(__file__).resolve().parents[1] / "web" / "index.html"
        if not html_file.is_file():
            return HTMLResponse("<h1>OpenGuard Console not found</h1>", status_code=404)
        return HTMLResponse(html_file.read_text(encoding="utf-8"))

    @app.get("/health", response_model=HealthResponse, tags=["System"])
    async def health() -> HealthResponse:
        dlq = getattr(broker, "dead_letter_queue", [])
        return HealthResponse(
            status="ok",
            rules_version=pipeline.rules_version,
            dlq_count=len(dlq),
        )

    @app.get("/metrics", response_class=PlainTextResponse, tags=["System"])
    async def prometheus_metrics() -> PlainTextResponse:
        """标准 Prometheus 抓取端点（暴露审核总量、P50/P95/P99 耗时、缓存命中率、L2 成本节省率）。"""
        return PlainTextResponse(
            content=pipeline.metrics.render_prometheus(),
            media_type="text/plain; version=0.0.4; charset=utf-8",
        )

    @app.get("/api/v1/metrics/summary", tags=["System"])
    async def metrics_summary() -> dict:
        """JSON 格式监控指标摘要（方便工作台大盘或排查直接查看）。"""
        return pipeline.metrics.snapshot()

    @app.post("/api/v1/moderate/sync", response_model=SyncModerateResponse, tags=["Moderation"])
    async def moderate_sync(req: ModerateRequest) -> SyncModerateResponse:
        """同步快审接口：适合纯文本、小 JSON，毫秒级返回完整审核报告并单次原子落库。"""
        task_id = uuid.uuid4().hex[:16]
        try:
            report = await pipeline.moderate(
                payload=req.payload,
                work_dir=effective_work / task_id,
                scene=req.scene,
                force_deep=req.force_deep,
                cleanup_work_dir=cfg.cleanup_work_dir,
                cleanup_base_dir=effective_work,
            )
            await repo.save_completed_task(
                task_id=task_id,
                queue="sync",
                scene=req.scene,
                report=report,
                rules_version=pipeline.rules_version,
            )
        except Exception as exc:
            await repo.save_failed_task(
                task_id=task_id, queue="sync", scene=req.scene, error=str(exc)
            )
            raise HTTPException(status_code=500, detail=f"审核执行失败: {exc}") from exc

        return SyncModerateResponse(
            task_id=task_id,
            rules_version=pipeline.rules_version,
            report=report,
        )

    @app.post(
        "/api/v1/moderate/async",
        response_model=AsyncTaskSubmittedResponse,
        status_code=202,
        tags=["Moderation"],
    )
    async def moderate_async(
        req: AsyncModerateRequest, request: Request
    ) -> AsyncTaskSubmittedResponse:
        """异步审核入口：把任务投递进快/慢队列立刻返回 task_id，后续通过 GET /tasks/{task_id} 查结果。"""
        task_id = uuid.uuid4().hex[:16]
        tenant: TenantRecord | None = getattr(request.state, "tenant", None)
        effective_cb = req.callback_url or (tenant.webhook_url if tenant else None)
        await repo.create_task(
            task_id=task_id,
            queue=req.queue,
            scene=req.scene,
            status=TaskStatus.PENDING,
            callback_url=effective_cb,
        )
        await broker.publish(
            AuditJob(
                task_id=task_id,
                queue=req.queue,
                payload=req.payload,
                scene=req.scene,
                force_deep=req.force_deep,
                callback_url=effective_cb,
            )
        )
        return AsyncTaskSubmittedResponse(
            task_id=task_id, status=TaskStatus.PENDING, queue=req.queue
        )

    @app.post("/api/v1/moderate/upload", tags=["Moderation"])
    async def moderate_upload(
        request: Request,
        file: UploadFile = File(..., description="任意图片 / 音频 / 视频 / JSON / 文本文件"),
        scene: str = Form("public_feed"),
        async_mode: bool = Form(True, description="True 走异步重任务队列；False 同步等待结果"),
        force_deep: bool = Form(False, description="True 强制调用 L2 多模态大模型深审（适用于图片/视频抽帧）"),
        callback_url: str | None = Form(None, description="可选：异步审核完成后的 Webhook 回调地址"),
    ):
        """
        大文件流式上传审核接口：
        按 1MB 分块流式写入磁盘（防止大视频撑爆 8G 内存），再交由拆包与漏斗引擎审核。
        """
        task_id = uuid.uuid4().hex[:16]
        safe_name = Path(file.filename or "upload.bin").name
        upload_dir = effective_work / task_id / "uploads"
        upload_dir.mkdir(parents=True, exist_ok=True)
        saved_path = upload_dir / safe_name

        with open(saved_path, "wb") as out:
            while chunk := await file.read(UPLOAD_CHUNK_BYTES):
                out.write(chunk)
        await file.close()

        queue_name: QueueName = (
            "audit.heavy"
            if saved_path.suffix.lower() in {".mp4", ".mov", ".mkv", ".wav", ".mp3", ".gif"}
            else "audit.fast"
        )
        tenant: TenantRecord | None = getattr(request.state, "tenant", None)
        effective_cb = callback_url or (tenant.webhook_url if tenant else None)

        if async_mode:
            await repo.create_task(
                task_id=task_id,
                queue=queue_name,
                scene=scene,
                status=TaskStatus.PENDING,
                callback_url=effective_cb,
            )
            await broker.publish(
                AuditJob(
                    task_id=task_id,
                    queue=queue_name,
                    payload=str(saved_path),
                    scene=scene,
                    force_deep=force_deep,
                    callback_url=effective_cb,
                )
            )
            return AsyncTaskSubmittedResponse(
                task_id=task_id, status=TaskStatus.PENDING, queue=queue_name
            )

        try:
            report = await pipeline.moderate(
                payload=saved_path,
                work_dir=effective_work / task_id,
                scene=scene,
                force_deep=force_deep,
                cleanup_work_dir=cfg.cleanup_work_dir,
                cleanup_base_dir=effective_work,
            )
            await repo.save_completed_task(
                task_id=task_id,
                queue="sync_upload",
                scene=scene,
                report=report,
                rules_version=pipeline.rules_version,
            )
        except Exception as exc:
            await repo.save_failed_task(
                task_id=task_id, queue="sync_upload", scene=scene, error=str(exc)
            )
            raise HTTPException(status_code=500, detail=f"文件审核执行失败: {exc}") from exc
        return SyncModerateResponse(
            task_id=task_id, rules_version=pipeline.rules_version, report=report
        )

    @app.get("/api/v1/tasks/{task_id}", response_model=AuditTaskRecord, tags=["Tasks & Review"])
    async def get_task(task_id: str) -> AuditTaskRecord:
        record = await repo.get_task(task_id)
        if not record:
            raise HTTPException(status_code=404, detail=f"任务不存在: {task_id}")
        return record

    @app.get("/api/v1/tasks", response_model=list[AuditTaskRecord], tags=["Tasks & Review"])
    async def list_tasks(
        action: Action | None = Query(None, description="按处置动作过滤，如 action=review 查人工复审队列"),
        limit: int = Query(50, ge=1, le=200),
    ) -> list[AuditTaskRecord]:
        return await repo.list_tasks(action=action, limit=limit)

    @app.get("/api/v1/rules", response_model=RulesConfig, tags=["Rules"])
    async def get_rules() -> RulesConfig:
        """查看当前生效的风控规则配置（词库、白名单、黑库、场景阈值）。"""
        return pipeline.current_rules

    @app.get("/api/v1/rules/history", response_model=list[RuleHistoryEntry], tags=["Rules"])
    async def list_rule_history(
        limit: int = Query(20, ge=1, le=100),
    ) -> list[RuleHistoryEntry]:
        """查看规则变更审计历史（版本、操作来源、词条与黑库数量、生效时间）。"""
        return await repo.list_rule_history(limit=limit)

    @app.post("/api/v1/rules/reload", response_model=RulesReloadResponse, tags=["Rules"])
    async def reload_rules(new_rules: RulesConfig) -> RulesReloadResponse:
        await repo.save_rules(new_rules, updated_by="api_reload")
        pipeline.reload_rules(new_rules)
        # 广播到 Kafka audit.rules.sync，通知所有独立运行的 worker-fast / worker-heavy 容器秒级同步
        await broker.publish_rule_update(new_rules)
        return RulesReloadResponse(
            ok=True,
            rules_version=pipeline.rules_version,
            keyword_count=len(new_rules.keywords),
            whitelist_count=len(new_rules.whitelist_phrases),
            blocked_domain_count=len(new_rules.blocked_domains),
        )

    @app.post(
        "/api/v1/tasks/{task_id}/review",
        response_model=ReviewDecisionResponse,
        tags=["Tasks & Review"],
    )
    async def review_task(
        task_id: str, req: ReviewDecisionRequest
    ) -> ReviewDecisionResponse:
        """
        人工复审裁决 + 数据飞轮闭环：
        审核员确认违规后，可一键把该内容里的所有图片/音视频指纹（SHA-256 + dHash）
        或新发现的暗语词条实时回流到 L0 黑库并热生效！
        """
        record = await repo.get_task(task_id)
        if not record:
            raise HTTPException(status_code=404, detail=f"任务不存在: {task_id}")

        summary = f"[人工复审: {req.decision.value.upper()}] {req.reviewer_note}"
        await repo.update_review_decision(task_id, req.decision, summary)

        added_hashes = 0
        added_dhashes = 0
        added_kw: str | None = None
        need_reload = False
        updated_rules = pipeline.current_rules.model_copy(deep=True)

        if req.add_media_to_blacklist and record.report is not None:
            for node in record.report.asset_tree.flatten():
                if node.modality in {Modality.IMAGE, Modality.AUDIO, Modality.VIDEO}:
                    if node.sha256 and node.sha256 not in updated_rules.blacklisted_hashes:
                        updated_rules.blacklisted_hashes[node.sha256] = req.reviewer_note
                        added_hashes += 1
                        need_reload = True
                    dhash = node.metadata.get("dhash")
                    if (
                        node.modality == Modality.IMAGE
                        and isinstance(dhash, str)
                        and dhash not in updated_rules.blacklisted_image_dhashes
                    ):
                        updated_rules.blacklisted_image_dhashes[dhash] = req.reviewer_note
                        added_dhashes += 1
                        need_reload = True

        if req.add_keyword and req.add_keyword.strip():
            kw = req.add_keyword.strip()
            updated_rules.keywords.append(
                KeywordRule(
                    word=kw,
                    category="reviewer_added",
                    score=0.98,
                    reason=f"人审沉淀规则: {req.reviewer_note}",
                )
            )
            added_kw = kw
            need_reload = True

        if need_reload:
            updated_rules.version = f"{updated_rules.version.split('+rev')[0]}+rev-{task_id[:6]}"
            await repo.save_rules(updated_rules, updated_by=f"review:{task_id[:8]}")
            pipeline.reload_rules(updated_rules)
            # 数据飞轮入黑库后，立即通过 Kafka 广播给集群所有独立 Worker 节点生效
            await broker.publish_rule_update(updated_rules)

        # 人工复审改判后，向原业务 callback_url 二次推送 Webhook，自动触发业务侧上架恢复或下架！
        review_event = {
            "event": "audit.reviewed",
            "task_id": task_id,
            "scene": record.scene,
            "action": req.decision.value,
            "risk_score": record.risk_score,
            "summary": summary,
            "stages_executed": ["L3_REVIEW"],
            "rules_version": pipeline.rules_version,
        }
        if hasattr(broker, "publish_event"):
            await broker.publish_event(review_event)
        if record.callback_url:
            await notifier.notify(record.callback_url, review_event)

        return ReviewDecisionResponse(
            task_id=task_id,
            final_action=req.decision,
            summary=summary,
            added_hashes=added_hashes,
            added_dhashes=added_dhashes,
            added_keyword=added_kw,
            rules_version=pipeline.rules_version,
        )

    @app.get("/api/v1/tenants", response_model=list[TenantPublicResponse], tags=["Tenants & SDK"])
    async def list_tenants() -> list[TenantPublicResponse]:
        """查看所有已接入的业务租户（密钥脱敏展示）。"""
        rows = await repo.list_tenants()
        return [
            TenantPublicResponse(
                tenant_id=t.tenant_id,
                name=t.name,
                api_key_masked=mask_api_key(t.api_key),
                default_scene=t.default_scene,
                webhook_url=t.webhook_url,
                rate_limit_rps=t.rate_limit_rps,
                rate_limit_burst=t.rate_limit_burst,
                enabled=t.enabled,
                created_at=t.created_at,
            )
            for t in rows
        ]

    @app.post(
        "/api/v1/tenants",
        response_model=TenantCreatedResponse,
        status_code=201,
        tags=["Tenants & SDK"],
    )
    async def create_tenant(req: TenantCreateRequest) -> TenantCreatedResponse:
        """自助创建业务租户：签发独立 API Key、绑定默认回调与限流配额，免重启即时生效。"""
        tenant = TenantRecord(
            tenant_id=f"app_{uuid.uuid4().hex[:8]}",
            name=req.name.strip(),
            api_key=f"og_live_{secrets.token_hex(16)}",
            default_scene=req.default_scene.strip() or "public_feed",
            webhook_url=req.webhook_url.strip() if req.webhook_url and req.webhook_url.strip() else None,
            rate_limit_rps=req.rate_limit_rps,
            rate_limit_burst=req.rate_limit_burst,
            enabled=True,
            created_at=utc_now_iso(),
        )
        await repo.create_tenant(tenant)
        _activate_tenant(tenant)
        return TenantCreatedResponse(
            tenant_id=tenant.tenant_id,
            name=tenant.name,
            api_key=tenant.api_key,
            api_key_masked=mask_api_key(tenant.api_key),
            default_scene=tenant.default_scene,
            webhook_url=tenant.webhook_url,
            rate_limit_rps=tenant.rate_limit_rps,
            rate_limit_burst=tenant.rate_limit_burst,
            enabled=tenant.enabled,
            created_at=tenant.created_at,
        )

    @app.delete("/api/v1/tenants/{tenant_id}", tags=["Tenants & SDK"])
    async def delete_tenant(tenant_id: str) -> dict[str, bool]:
        """吊销并删除业务租户，其 API Key 与限流桶立刻失效。"""
        deleted = await repo.delete_tenant(tenant_id)
        if not deleted:
            raise HTTPException(status_code=404, detail=f"租户不存在: {tenant_id}")
        tenant_registry.pop(tenant_id, None)
        auth_guard.revoke_tenant(tenant_id)
        rate_limiter.remove_override(f"tenant:{tenant_id}")
        return {"ok": True}

    demo_router, demo_store = create_demo_router(
        pipeline=pipeline,
        repo=repo,
        broker=broker,
        work_dir=effective_work,
        webhook_secret=cfg.webhook_secret,
    )
    app.include_router(demo_router)
    app.state.demo_store = demo_store

    return app


app = create_app()
