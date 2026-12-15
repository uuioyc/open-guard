from __future__ import annotations

import logging
import shutil
import time
from pathlib import Path

logger = logging.getLogger("openguard.cleanup")


def safe_remove_work_dir(target_dir: Path, base_dir: Path | None = None) -> bool:
    """
    安全清理单次审核任务的临时工作目录（视频抽帧图、剥离 WAV、远程下载 OSS 媒体等）：
    - 防误删：若提供 base_dir，仅允许删除严格位于 base_dir 之下的子目录
    - 容错：删除异常仅记告警，绝不影响主审核流程返回
    """
    try:
        resolved = target_dir.resolve()
        if not resolved.exists():
            return False
        if base_dir is not None:
            resolved_base = base_dir.resolve()
            if resolved == resolved_base or resolved_base not in resolved.parents:
                logger.warning("拒绝越界清理目录: target=%s base=%s", resolved, resolved_base)
                return False
        shutil.rmtree(resolved, ignore_errors=True)
        return not resolved.exists()
    except Exception as exc:  # noqa: BLE001
        logger.warning("清理临时工作目录失败 (%s): %s", target_dir, exc)
        return False


def cleanup_stale_work_dirs(
    root_dir: Path,
    max_age_sec: float = 3600.0,
    exclude_prefixes: tuple[str, ...] = ("demo_",),
) -> int:
    """
    兜底清理长时间遗留的孤儿临时目录（例如 Worker 异常崩溃或重启残留的视频抽帧目录），
    防止长期运行后容器磁盘被塞满。返回已清理的目录数量。
    """
    if not root_dir.is_dir():
        return 0
    now = time.time()
    removed = 0
    for child in root_dir.iterdir():
        if not child.is_dir():
            continue
        if any(child.name.startswith(prefix) for prefix in exclude_prefixes):
            continue
        try:
            age = now - child.stat().st_mtime
            if age >= max_age_sec:
                shutil.rmtree(child, ignore_errors=True)
                removed += 1
        except OSError:
            continue
    return removed
