from __future__ import annotations

import asyncio
import sys
import tempfile
from pathlib import Path

from PIL import Image

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.core.models import compute_file_sha256
from app.core.pipeline import create_pipeline_from_rules
from app.core.rules import KeywordRule, load_rules_file


def print_report(title: str, report) -> None:
    print(f"=== {title} ===")
    print(f"处置动作: {report.action.value.upper()} | 综合风险分: {report.risk_score} | 场景: {report.scene}")
    print(f"经过漏斗层: {' -> '.join(report.stages_executed)}")
    print(f"决策理由: {report.summary}")
    if report.hits:
        print("命中证据:")
        for hit in report.hits:
            print(f"  - [{hit.tier}/{hit.detector}] {hit.source_path} | {hit.category} ({hit.score}) -> {hit.reason}")
    print()


async def main() -> None:
    # 1. 从外部配置文件加载规则（代码里零敏感词硬编码）
    rules = load_rules_file(ROOT_DIR / "configs" / "rules.example.json")

    with tempfile.TemporaryDirectory(prefix="openguard_step2_") as tmp:
        tmp_path = Path(tmp)

        bad_img = tmp_path / "bad_qr.png"
        Image.new("RGB", (100, 100), color=(200, 30, 30)).save(bad_img)
        rules.blacklisted_hashes[compute_file_sha256(str(bad_img))] = "示例黑库图片"

        pipeline = create_pipeline_from_rules(rules, use_mock_l2=True)

        # 场景 1：正常内容
        r1 = await pipeline.moderate({"title": "今天天气真好"}, work_dir=tmp_path / "w1")
        print_report("场景 1：正常内容（L0 秒放行）", r1)

        # 场景 2：夹杂零宽字的示例高危词 -> L0 短路拦截
        r2 = await pipeline.moderate({"title": "这里是测\u200b试\u200c高危词演示"}, work_dir=tmp_path / "w2")
        print_report("场景 2：对抗示例高危词（L0 短路拦截，不调 L2）", r2)

        # 场景 3：白名单防误杀（虽然包含“测试高危词”，但有“官方反诈提醒”白名单短语 -> 放行）
        r3 = await pipeline.moderate(
            {"title": "官方反诈提醒：请警惕包含测试高危词的陌生信息"},
            work_dir=tmp_path / "w3",
        )
        print_report("场景 3：白名单防误杀（科普提醒不被误封）", r3)

        # 场景 4：灰区引流 -> L0 -> L2 升级精判
        r4 = await pipeline.moderate(
            {"title": "资料整理好了，私聊加\u200b微\u200c信 ＶＸ：１２３"},
            work_dir=tmp_path / "w4",
            scene="public_feed",
        )
        print_report("场景 4：灰区引流（L0 -> L2 升级精判）", r4)

        # 场景 5：运行中【热重载】新增一条紧急规则（不重启流水线，立刻生效！）
        before_reload = await pipeline.moderate({"title": "突发新暗语ABC"}, work_dir=tmp_path / "w5a")
        print_report("场景 5A：热重载前（未命中，放行）", before_reload)

        updated_rules = rules.model_copy(deep=True)
        updated_rules.version = "example-1.0.1-hotfix"
        updated_rules.keywords.append(
            KeywordRule(word="突发新暗语ABC", category="emergency_rule", score=0.97, reason="热更新紧急拦截词")
        )
        pipeline.reload_rules(updated_rules)

        after_reload = await pipeline.moderate({"title": "突发新暗语ABC"}, work_dir=tmp_path / "w5b")
        print_report(f"场景 5B：热重载后 (version={pipeline.rules_version}) 立刻生效拦截", after_reload)


if __name__ == "__main__":
    asyncio.run(main())
