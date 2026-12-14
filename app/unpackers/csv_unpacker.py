from __future__ import annotations

import asyncio
import csv
from pathlib import Path

from app.core.models import Asset, Modality, compute_file_sha256
from app.unpackers.base import BaseUnpacker, UnpackContext


class CsvUnpacker(BaseUnpacker):
    """
    CSV / TSV 表格拆包插件（标准库零依赖）：
    - 自动兼容 UTF-8 BOM (Excel 导出中文 CSV 常见格式)
    - 把每一行转成子 Modality.JSON 节点 (#row[0], #row[1]...)，
      后续 JsonUnpacker / TextUnpacker / ImageUnpacker 会自动递归接力检查每一列！
    """

    name = "csv"

    def __init__(self, max_rows: int = 500) -> None:
        self.max_rows = max_rows

    def can_handle(self, asset: Asset) -> bool:
        if asset.modality != Modality.DOCUMENT or not asset.file_path:
            return False
        return Path(asset.file_path).suffix.lower() in {".csv", ".tsv"}

    async def unpack(self, asset: Asset, ctx: UnpackContext) -> list[Asset]:
        assert asset.file_path is not None
        return await asyncio.to_thread(self._parse_sync, asset)

    def _parse_sync(self, asset: Asset) -> list[Asset]:
        path = Path(asset.file_path or "")
        if not path.is_file():
            asset.metadata["error"] = "file_not_found"
            return []

        if not asset.sha256:
            asset.sha256 = compute_file_sha256(str(path))

        delimiter = "\t" if path.suffix.lower() == ".tsv" else ","
        children: list[Asset] = []
        total_rows = 0

        with open(path, "r", encoding="utf-8-sig", errors="ignore", newline="") as f:
            reader = csv.DictReader(f, delimiter=delimiter)
            asset.metadata["columns"] = list(reader.fieldnames or [])
            for idx, row in enumerate(reader):
                total_rows += 1
                if idx >= self.max_rows:
                    asset.metadata["truncated"] = True
                    break
                # 去掉 None key（行尾多余逗号产生的列）
                clean_row = {str(k): v for k, v in row.items() if k is not None}
                children.append(
                    Asset(
                        modality=Modality.JSON,
                        source_path=f"{asset.source_path}#row[{idx}]",
                        raw_data=clean_row,
                    )
                )

        asset.metadata["row_count"] = len(children)
        asset.metadata["total_seen_rows"] = total_rows
        return children
