from __future__ import annotations

import http.server
import io
import os
import socketserver
import tempfile
import threading
import time
import unittest
from pathlib import Path

from PIL import Image

from app.core.cleanup import cleanup_stale_work_dirs, safe_remove_work_dir
from app.core.models import Action
from app.core.pipeline import create_pipeline_from_rules
from app.core.rules import load_rules_file
from app.unpackers import create_default_engine
from app.unpackers.url_media_unpacker import validate_remote_url

RULES_EXAMPLE_PATH = Path(__file__).resolve().parents[1] / "configs" / "rules.example.json"


class _MockOssServer:
    """本地轻量 HTTP 模拟 OSS/S3 服务，用于测试真实流式拉取、体积超限截断与重定向。"""

    def __init__(self, routes: dict[str, tuple[int, str, bytes]]) -> None:
        self.routes = routes

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(h_self):  # noqa: N802
                if h_self.path == "/redirect_private":
                    h_self.send_response(302)
                    h_self.send_header("Location", "http://169.254.169.254/latest/meta-data/a.png")
                    h_self.end_headers()
                    return
                entry = routes.get(h_self.path)
                if not entry:
                    h_self.send_response(404)
                    h_self.end_headers()
                    return
                code, ct, body = entry
                h_self.send_response(code)
                h_self.send_header("Content-Type", ct)
                h_self.send_header("Content-Length", str(len(body)))
                h_self.end_headers()
                h_self.wfile.write(body)

            def log_message(h_self, format, *args):  # noqa: A002
                return

        self._httpd = socketserver.TCPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def __enter__(self) -> _MockOssServer:
        self._thread.start()
        return self

    def __exit__(self, *args) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


class TestRemoteMediaAndCleanup(unittest.IsolatedAsyncioTestCase):
    def test_ssrf_blocks_private_loopback_metadata_and_non_http_schemes(self) -> None:
        bad_urls = [
            "http://127.0.0.1:8000/a.png",
            "http://localhost/secret.mp4",
            "http://169.254.169.254/latest/meta-data/a.png",
            "http://10.0.0.5/internal.csv",
            "http://192.168.1.10/photo.jpg",
            "file:///etc/passwd",
            "ftp://1.2.3.4/a.png",
        ]
        for url in bad_urls:
            ok, reason = validate_remote_url(url, allow_private=False)
            self.assertFalse(ok, msg=f"SSRF 校验应当拦截: {url}")
            self.assertTrue(reason.startswith("ssrf_"), msg=f"unexpected reason: {reason}")

        # 公网 IP 应正常放行
        ok_pub, reason_pub = validate_remote_url("https://8.8.8.8/demo.png", allow_private=False)
        self.assertTrue(ok_pub, msg=f"公网地址不应被误拦: {reason_pub}")

    async def test_remote_oss_image_and_csv_streaming_fetch_and_auto_cleanup(self) -> None:
        img_buf = io.BytesIO()
        Image.new("RGB", (120, 80), color=(30, 120, 220)).save(img_buf, format="PNG")
        csv_bytes = "user,msg\nalice,天气不错\nbob,暗藏 测★试高危词\n".encode("utf-8-sig")
        huge_bytes = b"X" * 4096

        routes = {
            "/bucket/poster.png": (200, "image/png", img_buf.getvalue()),
            "/bucket/comments.csv": (200, "text/csv", csv_bytes),
            "/bucket/too_big.png": (200, "image/png", huge_bytes),
        }

        with _MockOssServer(routes) as oss, tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            rules = load_rules_file(RULES_EXAMPLE_PATH)

            # 1. 远程 OSS 图片 URL -> 自动流式拉取 -> ImageUnpacker + OCR -> L0 拦截 + 审完自动删临时目录！
            engine = create_default_engine(
                enable_remote_fetch=True,
                remote_allow_private=True,
                remote_max_bytes=2048,
                ocr_fn=lambda _p: "隐藏广告 测\u200b试高危词",
            )
            pipeline = create_pipeline_from_rules(rules, use_mock_l2=True, unpacker_engine=engine)
            task_dir_1 = base / "task_img_1"
            rep_img = await pipeline.moderate(
                payload={"poster_url": f"http://127.0.0.1:{oss.port}/bucket/poster.png"},
                work_dir=task_dir_1,
                cleanup_work_dir=True,
                cleanup_base_dir=base,
            )
            self.assertEqual(rep_img.action, Action.BLOCK)
            self.assertEqual(rep_img.hits[0].source_path, "$.poster_url#remote_media#ocr")
            # 审完后该任务的临时目录已被自动清空，防止磁盘打满
            self.assertFalse(task_dir_1.exists())

            # 2. 远程 OSS CSV URL -> 自动流式拉取 -> CsvUnpacker 逐行拆包 -> 行级溯源拦截！
            task_dir_2 = base / "task_csv_2"
            rep_csv = await pipeline.moderate(
                payload={"csv_url": f"http://127.0.0.1:{oss.port}/bucket/comments.csv"},
                work_dir=task_dir_2,
                cleanup_work_dir=True,
                cleanup_base_dir=base,
            )
            self.assertEqual(rep_csv.action, Action.BLOCK)
            self.assertEqual(rep_csv.hits[0].source_path, "$.csv_url#remote_media#row[1].msg")
            self.assertFalse(task_dir_2.exists())

            # 3. 体积超限（4096 > max_bytes=2048）自动中止下载并记录错误
            rep_big = await pipeline.moderate(
                payload={"big": f"http://127.0.0.1:{oss.port}/bucket/too_big.png"},
                work_dir=base / "task_big",
                cleanup_work_dir=True,
                cleanup_base_dir=base,
            )
            url_node = rep_big.asset_tree.children[0]
            self.assertEqual(url_node.metadata.get("remote_fetch_error"), "exceeds_max_bytes")

    def test_cleanup_safety_guard_and_stale_dir_reaper(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            # 越界目录（base 本身）绝不允许删除
            self.assertFalse(safe_remove_work_dir(base, base_dir=base))
            self.assertTrue(base.exists())

            old_task = base / "stale_task_001"
            fresh_task = base / "fresh_task_002"
            demo_dir = base / "demo_post_keep"
            for d in (old_task, fresh_task, demo_dir):
                d.mkdir()
                (d / "f.bin").write_bytes(b"123")

            old_ts = time.time() - 7200
            os.utime(old_task, (old_ts, old_ts))
            os.utime(demo_dir, (old_ts, old_ts))

            removed = cleanup_stale_work_dirs(base, max_age_sec=3600)
            self.assertEqual(removed, 1)
            self.assertFalse(old_task.exists())
            self.assertTrue(fresh_task.exists())
            # demo_ 前缀目录受保护不被误删
            self.assertTrue(demo_dir.exists())


if __name__ == "__main__":
    unittest.main()
