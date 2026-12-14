from __future__ import annotations

import re
import unicodedata

# 1. 零宽与不可见对抗字符
ZERO_WIDTH_RE = re.compile(r"[\u00ad\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]")

# 2. 保护正文里的正常 URL（清洗完再无损还原，避免把网址里的 - _ . / 误删）
URL_PROTECT_RE = re.compile(r"https?://[^\s<>\"')\]）]+", re.IGNORECASE)

# 3. 夹杂在两个汉字之间的干扰符号与空格（如 "加 ★ 微 - 信" / "测 试 高 危 词"）
# 注意：使用前后预查 (?<=汉字)...(?=汉字)，绝不破坏英文单词间的正常空格！
CJK_NOISE_RE = re.compile(
    r"(?<=[\u4e00-\u9fff])[\s★☆※•·\-—–_./|*~`^+=#♥❤●○◆◇■□▲△✦✧]+(?=[\u4e00-\u9fff])"
)

# 4. 连续空白折叠
MULTI_SPACE_RE = re.compile(r"\s+")

# 5. 常见通用引流谐音/Emoji 暗语归一化（无害且高频的社交平台变体，可扩展）
DEFAULT_VARIANT_REPLACEMENTS: tuple[tuple[str, str], ...] = (
    ("➕", "加"),
    ("🛰️", "微信"),
    ("🛰", "微信"),
    ("💚", "微信"),
    ("薇信", "微信"),
    ("威信", "微信"),
    ("微芯", "微信"),
    ("v信", "微信"),
    ("V信", "微信"),
    ("v芯", "微信"),
    ("V芯", "微信"),
    ("加v", "加微信"),
    ("加V", "加微信"),
)


def normalize_adversarial_text(
    text: str,
    extra_variants: dict[str, str] | None = None,
) -> str:
    """
    多阶段文本去对抗归一化流水线：
    Step 1: 提取并占位保护所有 URL
    Step 2: 清除零宽/不可见控制字符
    Step 3: Unicode NFKC 兼容归一化（全角字母数字、圈字 ①②③ -> 半角标准字符）
    Step 4: 清理夹在汉字之间的干扰符号与拆分空格（循环直到收敛，处理多层插符）
    Step 5: 常见谐音 / Emoji 暗语变体映射（如 ➕🛰️ / 薇★信 -> 加微信）
    Step 6: 折叠多余空白并无损还原 URL
    """
    if not text:
        return ""

    # Step 1: 占位保护 URL
    protected_urls: list[str] = []

    def _stash_url(match: re.Match[str]) -> str:
        idx = len(protected_urls)
        protected_urls.append(match.group(0))
        return f" __OGURL{idx}__ "

    cleaned = URL_PROTECT_RE.sub(_stash_url, text)

    # Step 2: 清除零宽字符
    cleaned = ZERO_WIDTH_RE.sub("", cleaned)

    # Step 3: NFKC 归一化（全角/圈字转半角）
    cleaned = unicodedata.normalize("NFKC", cleaned)

    # Step 4: 去除汉字中间的干扰符号与空格
    cleaned = CJK_NOISE_RE.sub("", cleaned)

    # Step 5: 变体/谐音/Emoji 映射（再次清理可能新拼接出的汉字间噪音）
    for src, dst in DEFAULT_VARIANT_REPLACEMENTS:
        if src in cleaned:
            cleaned = cleaned.replace(src, dst)
    if extra_variants:
        for src, dst in extra_variants.items():
            if src in cleaned:
                cleaned = cleaned.replace(src, dst)
    # 还原单字简称（如 "加微 123" -> "加微信 123"，注意避免把已有"加微信"重复替换）
    cleaned = re.sub(r"加微(?!信)", "加微信", cleaned)
    cleaned = CJK_NOISE_RE.sub("", cleaned)

    # Step 6: 空白规整并还原被保护的 URL
    cleaned = MULTI_SPACE_RE.sub(" ", cleaned).strip()
    for idx, url in enumerate(protected_urls):
        cleaned = cleaned.replace(f"__OGURL{idx}__", url)

    return cleaned
