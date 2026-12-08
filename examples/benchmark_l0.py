from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.core.aho_corasick import AhoCorasickMatcher


def main() -> None:
    word_count = 20_000
    text_count = 500
    words = [f"违规暗语模板_{i:05d}" for i in range(word_count)]
    sample_text = (
        "这是一条模拟抖音评论区的普通中文内容，长度大约八十个字左右，"
        "里面夹杂一条命中的词条：违规暗语模板_19888，用来对比暴力循环和 AC 自动机的扫描耗时差异。"
    )

    print(f"词库规模: {word_count:,} 条 | 压测文本数: {text_count:,} 条\n")

    # 1. 暴力 for 循环基准
    t0 = time.perf_counter()
    brute_hits = 0
    for _ in range(text_count):
        for w in words:
            if w in sample_text:
                brute_hits += 1
    brute_ms = (time.perf_counter() - t0) * 1000

    # 2. AC 自动机（编译一次 + 反复扫描）
    t_build_0 = time.perf_counter()
    matcher: AhoCorasickMatcher[str] = AhoCorasickMatcher()
    for w in words:
        matcher.add(w, w)
    matcher.build()
    build_ms = (time.perf_counter() - t_build_0) * 1000

    t1 = time.perf_counter()
    ac_hits = 0
    for _ in range(text_count):
        ac_hits += len(matcher.search(sample_text))
    ac_ms = (time.perf_counter() - t1) * 1000

    assert brute_hits == ac_hits == text_count

    print(f"[暴力 for 循环] 总耗时: {brute_ms:8.2f} ms | 单条平均: {brute_ms / text_count:.3f} ms")
    print(
        f"[AC 自动机 ({matcher.backend})] 编译耗时: {build_ms:.2f} ms (仅热更新时一次)\n"
        f"                  总扫描耗时: {ac_ms:8.2f} ms | 单条平均: {ac_ms / text_count:.4f} ms"
    )
    print(f"\n>>> AC 自动机提速倍率: {brute_ms / max(ac_ms, 1e-6):.1f}x")


if __name__ == "__main__":
    main()
