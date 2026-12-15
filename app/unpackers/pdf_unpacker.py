from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any

from app.core.models import Asset, Modality, compute_file_sha256
from app.unpackers.base import BaseUnpacker, UnpackContext

# 自定义 PDF 提取回调类型：(pdf_path, work_dir, max_pages) -> list[(page_no, page_text, optional_image_path)]
PdfExtractFn = Callable[[Path, Path, int], list[tuple[int, str, Path | None]]]


class PdfUnpacker(BaseUnpacker):
    """
    PDF 文档拆包插件：
    - 若安装了 PyMuPDF (`pip install -e '.[docs]'`)，自动按页提取正文文本 (#page[1]#text)
      并渲染页面截图 (#page[1]#image)，自动接力给 TextUnpacker / ImageUnpacker / OCR / VLM！
    - 未安装 PyMuPDF 时优雅降级记录提示，零崩溃；支持注入 extract_fn 便于测试与扩展。
    """

    name = "pdf"

    def __init__(
        self,
        max_pages: int = 10,
        render_images: bool = True,
        extract_fn: PdfExtractFn | None = None,
    ) -> None:
        self.max_pages = max_pages
        self.render_images = render_images
        self._extract_fn = extract_fn

    def can_handle(self, asset: Asset) -> bool:
        if asset.modality != Modality.DOCUMENT or not asset.file_path:
            return False
        return Path(asset.file_path).suffix.lower() == ".pdf"

    async def unpack(self, asset: Asset, ctx: UnpackContext) -> list[Asset]:
        assert asset.file_path is not None
        return await asyncio.to_thread(self._extract_sync, asset, ctx)

    def _extract_sync(self, asset: Asset, ctx: UnpackContext) -> list[Asset]:
        path = Path(asset.file_path or "")
        if not path.is_file():
            asset.metadata["error"] = "file_not_found"
            return []

        if not asset.sha256:
            asset.sha256 = compute_file_sha256(str(path))

        out_dir = ctx.ensure_work_dir()
        pages: list[tuple[int, str, Path | None]]

        if self._extract_fn is not None:
            pages = self._extract_fn(path, out_dir, self.max_pages)
        else:
            pages = self._extract_with_pymupdf(path, out_dir, asset)

        asset.metadata["pages_extracted"] = len(pages)
        children: list[Asset] = []
        for page_no, page_text, img_path in pages:
            if page_text.strip():
                children.append(
                    Asset(
                        modality=Modality.TEXT,
                        source_path=f"{asset.source_path}#page[{page_no}]#text",
                        text=page_text,
                        metadata={"page": page_no},
                    )
                )
            if img_path is not None and img_path.is_file():
                ctx.extracted_files.append(img_path)
                children.append(
                    Asset(
                        modality=Modality.IMAGE,
                        source_path=f"{asset.source_path}#page[{page_no}]#image",
                        file_path=str(img_path),
                        mime_type="image/png",
                        metadata={"page": page_no, "is_extracted_frame": True},
                    )
                )

        return children

    def _extract_with_pymupdf(
        self, path: Path, out_dir: Path, asset: Asset
    ) -> list[tuple[int, str, Path | None]]:
        try:
            import pymupdf as fitz  # type: ignore[import-not-found]
        except ImportError:
            try:
                import fitz  # type: ignore[import-not-found]
            except ImportError:
                asset.metadata["pdf_engine_available"] = False
                asset.metadata["hint"] = "请安装 pymupdf (pip install -e '.[docs]') 以启用 PDF 按页拆包"
                return []

        results: list[tuple[int, str, Path | None]] = []
        doc: Any = fitz.open(str(path))
        try:
            asset.metadata["total_pages"] = len(doc)
            for idx in range(min(len(doc), self.max_pages)):
                page = doc[idx]
                page_no = idx + 1
                text = page.get_text("text") or ""
                img_path: Path | None = None
                if self.render_images:
                    pix = page.get_pixmap(dpi=120)
                    img_path = out_dir / f"{asset.asset_id}_p{page_no}.png"
                    pix.save(str(img_path))
                results.append((page_no, text, img_path))
        finally:
            doc.close()
        return results
