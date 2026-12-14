from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from PIL import Image

from app.core.models import Action
from app.core.pipeline import create_pipeline_from_file, create_pipeline_from_rules
from app.core.rules import load_rules_file
from app.unpackers import create_default_engine

RULES_EXAMPLE_PATH = Path(__file__).resolve().parents[1] / "configs" / "rules.example.json"


class TestDocumentUnpackers(unittest.IsolatedAsyncioTestCase):
    async def test_csv_unpacker_recursively_moderates_each_row_and_column(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            csv_file = tmp_path / "comments.csv"
            # 模拟 Excel 导出的 UTF-8 BOM 中文表格，第 2 行藏有插符对抗高危词
            csv_file.write_text(
                "user,comment,link\n"
                "alice,今天天气不错,https://example.com/ok\n"
                "bob,欢迎咨询 测★试-高_危词,https://example.com/ad\n",
                encoding="utf-8-sig",
            )

            pipeline = create_pipeline_from_file(RULES_EXAMPLE_PATH, use_mock_l2=False)
            report = await pipeline.moderate(csv_file, work_dir=tmp_path / "work")

            self.assertEqual(report.action, Action.BLOCK)
            # 精准定位到 CSV 表格第 2 行（索引 1）的 comment 列！
            self.assertEqual(report.hits[0].source_path, "$#row[1].comment")

    async def test_pdf_unpacker_extracts_page_text_and_page_image_for_ocr(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake_pdf = tmp_path / "brochure.pdf"
            fake_pdf.write_bytes(b"%PDF-1.4 dummy")

            def fake_pdf_extractor(_pdf: Path, out_dir: Path, _max_pages: int):
                page2_img = out_dir / "p2.png"
                Image.new("RGB", (120, 80), color=(255, 255, 255)).save(page2_img)
                return [
                    (1, "第一页是正常产品目录", None),
                    (2, "第二页附图", page2_img),
                ]

            engine = create_default_engine(
                pdf_extract_fn=fake_pdf_extractor,
                ocr_fn=lambda p: "扫描件暗藏 测\u200b试高危词" if p.endswith("p2.png") else "",
            )
            rules = load_rules_file(RULES_EXAMPLE_PATH)
            pipeline = create_pipeline_from_rules(rules, use_mock_l2=False, unpacker_engine=engine)

            report = await pipeline.moderate(fake_pdf, work_dir=tmp_path / "work")
            self.assertEqual(report.action, Action.BLOCK)
            # 完整递归链：PDF -> 第2页截图 -> OCR 抠字 -> 去对抗清洗 -> L0 拦截！
            self.assertEqual(report.hits[0].source_path, "$#page[2]#image#ocr")


if __name__ == "__main__":
    unittest.main()
