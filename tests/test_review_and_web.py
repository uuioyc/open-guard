from __future__ import annotations

import io
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from app.api.main import create_app

RULES_EXAMPLE_PATH = Path(__file__).resolve().parents[1] / "configs" / "rules.example.json"


def _make_textured_image_bytes(size: tuple[int, int] = (240, 160), fmt: str = "PNG") -> bytes:
    img = Image.new("RGB", (240, 160), color=(245, 245, 245))
    draw = ImageDraw.Draw(img)
    draw.rectangle([15, 15, 110, 145], fill=(25, 85, 215))
    draw.ellipse([130, 30, 225, 130], fill=(215, 45, 55))
    if size != (240, 160):
        img = img.resize(size)
    buf = io.BytesIO()
    if fmt == "JPEG":
        img.save(buf, format="JPEG", quality=45)
    else:
        img.save(buf, format="PNG")
    return buf.getvalue()


class TestWebConsoleAndDataFlywheel(unittest.TestCase):
    def test_web_console_and_human_review_flywheel(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            app = create_app(
                rules_path=RULES_EXAMPLE_PATH,
                db_path=tmp_path / "flywheel.db",
                work_dir=tmp_path / "work",
                use_mock_l2=True,
            )

            with TestClient(app) as client:
                # 1. 访问根路径 Web 审核工作台
                page = client.get("/")
                self.assertEqual(page.status_code, 200)
                self.assertIn("OpenGuard 内容安全审核工作台", page.text)

                # 2. 查询当前规则
                rules_resp = client.get("/api/v1/rules")
                self.assertEqual(rules_resp.status_code, 200)
                self.assertEqual(rules_resp.json()["version"], "example-1.0.0")

                # 3. 首次上传未知图片 -> 放行 (PASS)
                origin_png = _make_textured_image_bytes((240, 160), "PNG")
                r1 = client.post(
                    "/api/v1/moderate/upload",
                    files={"file": ("poster.png", io.BytesIO(origin_png), "image/png")},
                    data={"scene": "public_feed", "async_mode": "false"},
                )
                self.assertEqual(r1.status_code, 200)
                self.assertEqual(r1.json()["report"]["action"], "pass")
                task_id = r1.json()["task_id"]

                # 4. 审核员在工作台确认违规并点击【一键入黑库 (SHA256 + dHash)】+ 顺手沉淀新词
                rev = client.post(
                    f"/api/v1/tasks/{task_id}/review",
                    json={
                        "decision": "block",
                        "reviewer_note": "新型违规引流海报",
                        "add_media_to_blacklist": True,
                        "add_keyword": "飞轮新暗语",
                    },
                )
                self.assertEqual(rev.status_code, 200)
                rev_data = rev.json()
                self.assertEqual(rev_data["final_action"], "block")
                self.assertEqual(rev_data["added_hashes"], 1)
                self.assertEqual(rev_data["added_dhashes"], 1)
                self.assertEqual(rev_data["added_keyword"], "飞轮新暗语")

                # 5. 黑产把原图缩放并压成低质 JPG 再传上来 -> 立刻被 L0 dHash 黑库秒杀！
                evaded_jpg = _make_textured_image_bytes((150, 100), "JPEG")
                r2 = client.post(
                    "/api/v1/moderate/upload",
                    files={"file": ("evaded.jpg", io.BytesIO(evaded_jpg), "image/jpeg")},
                    data={"scene": "public_feed", "async_mode": "false"},
                )
                self.assertEqual(r2.status_code, 200)
                self.assertEqual(r2.json()["report"]["action"], "block")
                self.assertEqual(
                    r2.json()["report"]["hits"][0]["category"],
                    "similar_blacklisted_image",
                )

                # 6. 顺手验证人审沉淀的新暗语词也已热生效！
                r3 = client.post(
                    "/api/v1/moderate/sync",
                    json={"payload": "试一下飞轮新暗语能不能拦住"},
                )
                self.assertEqual(r3.status_code, 200)
                self.assertEqual(r3.json()["report"]["action"], "block")


if __name__ == "__main__":
    unittest.main()
