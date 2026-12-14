from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import time
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.core.models import Action
from app.core.pipeline import create_pipeline_from_file

DATASET_PATH = ROOT_DIR / "eval" / "benchmark_dataset.jsonl"
RULES_PATH = ROOT_DIR / "configs" / "rules.example.json"


@dataclass
class EvalSummary:
    name: str
    total: int
    tp: int
    fp: int
    tn: int
    fn: int
    l2_calls: int
    avg_ms: float
    category_stats: dict[str, dict[str, int]]

    @property
    def accuracy(self) -> float:
        return (self.tp + self.tn) / self.total if self.total else 0.0

    @property
    def precision(self) -> float:
        return self.tp / (self.tp + self.fp) if (self.tp + self.fp) else 0.0

    @property
    def recall(self) -> float:
        return self.tp / (self.tp + self.fn) if (self.tp + self.fn) else 0.0

    @property
    def f1(self) -> float:
        p, r = self.precision, self.recall
        return (2 * p * r / (p + r)) if (p + r) else 0.0

    @property
    def fpr(self) -> float:
        return self.fp / (self.fp + self.tn) if (self.fp + self.tn) else 0.0

    @property
    def l2_saved_ratio(self) -> float:
        return (self.total - self.l2_calls) / self.total if self.total else 0.0


async def evaluate_mode(
    samples: list[dict[str, str]],
    name: str,
    enable_l1: bool,
    enable_l2: bool,
    use_mock_l2: bool = True,
) -> EvalSummary:
    pipeline = create_pipeline_from_file(
        RULES_PATH,
        use_mock_l2=use_mock_l2,
        enable_l1=enable_l1,
    )
    if not enable_l2:
        pipeline.detectors = [d for d in pipeline.detectors if d.tier != "L2"]

    tp = fp = tn = fn = l2_calls = 0
    cat_stats: dict[str, dict[str, int]] = defaultdict(lambda: {"total": 0, "correct": 0, "flagged": 0})
    t0 = time.perf_counter()

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        for sample in samples:
            expected_violation = sample["label"] == "violation"
            report = await pipeline.moderate(
                payload=sample["text"],
                work_dir=tmp_path / sample["id"],
                scene="public_feed",
            )
            # 非 PASS（BLOCK / REVIEW / THROTTLE）视为命中风险拦截/管控
            predicted_violation = report.action != Action.PASS
            if "L2" in report.stages_executed:
                l2_calls += 1

            cat = sample["category"]
            cat_stats[cat]["total"] += 1
            if predicted_violation:
                cat_stats[cat]["flagged"] += 1
            if predicted_violation == expected_violation:
                cat_stats[cat]["correct"] += 1

            if expected_violation and predicted_violation:
                tp += 1
            elif not expected_violation and predicted_violation:
                fp += 1
            elif not expected_violation and not predicted_violation:
                tn += 1
            else:
                fn += 1

    elapsed_ms = (time.perf_counter() - t0) * 1000
    return EvalSummary(
        name=name,
        total=len(samples),
        tp=tp,
        fp=fp,
        tn=tn,
        fn=fn,
        l2_calls=l2_calls,
        avg_ms=elapsed_ms / len(samples) if samples else 0.0,
        category_stats=dict(cat_stats),
    )


def print_report(results: list[EvalSummary]) -> None:
    print("=" * 84)
    print(f"📊 OpenGuard 算法准确率与漏斗消融评测报告（样本总量: {results[0].total} 条）")
    print("=" * 84)
    header = f"{'评测模式':<26} | {'Acc':>6} | {'Prec':>6} | {'Recall':>6} | {'F1':>6} | {'FPR误杀':>7} | {'L2省钱率':>7} | {'均耗':>6}"
    print(header)
    print("-" * 84)
    for r in results:
        print(
            f"{r.name:<26} | {r.accuracy*100:5.1f}% | {r.precision*100:5.1f}% | "
            f"{r.recall*100:5.1f}% | {r.f1*100:5.1f}% | {r.fpr*100:6.2f}% | "
            f"{r.l2_saved_ratio*100:6.1f}% | {r.avg_ms:4.2f}ms"
        )

    best = results[-1]
    print("\n📌 [完整漏斗 (L0 + L1 + L2) 混淆矩阵]")
    print(f"  TP (正确拦截) = {best.tp} | FP (误杀) = {best.fp} | TN (正确放行) = {best.tn} | FN (漏放) = {best.fn}")

    print("\n📂 [分场景召回率 / 防误杀明细（消融对比：L0基线 -> 完整漏斗）]")
    base = results[0]
    for cat, st in best.category_stats.items():
        b_st = base.category_stats[cat]
        b_acc = b_st["correct"] / b_st["total"] * 100
        f_acc = st["correct"] / st["total"] * 100
        delta = f_acc - b_acc
        sign = "+" if delta >= 0 else ""
        print(f"  - {cat:<26} (n={st['total']:2d}): 基线 {b_acc:5.1f}% -> 完整 {f_acc:5.1f}% ({sign}{delta:.1f}%)")
    print("=" * 84)


async def main() -> None:
    samples = [
        json.loads(line)
        for line in DATASET_PATH.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    res_l0 = await evaluate_mode(samples, "1. 仅 L0 基线 (无 L1/L2)", enable_l1=False, enable_l2=False)
    res_l0_l1 = await evaluate_mode(samples, "2. L0 + L1 轻量漏斗", enable_l1=True, enable_l2=False)
    res_full = await evaluate_mode(samples, "3. 完整漏斗 (L0+L1+L2)", enable_l1=True, enable_l2=True)
    print_report([res_l0, res_l0_l1, res_full])


if __name__ == "__main__":
    asyncio.run(main())
