from __future__ import annotations

import math
import re
from dataclasses import dataclass

from app.core.models import Asset, Modality, RiskHit
from app.detectors.base import BaseDetector


@dataclass(frozen=True)
class _SignalRule:
    name: str
    category: str
    pattern: re.Pattern[str]
    weight: float
    description: str


# 结构化实体正则（识别词库无法穷举的变体联系方式、站外引流账号与欺诈话术）
_SIGNAL_RULES: tuple[_SignalRule, ...] = (
    _SignalRule(
        name="contact_wechat_handle",
        category="l1_external_contact",
        pattern=re.compile(
            r"(?:微\s*信|威\s*信|wechat|(?<![a-zA-Z0-9])(?:v\s*信|vx|wx))\s*(?:号|id)?\s*[:：=]?\s*[a-zA-Z0-9][a-zA-Z0-9_-]{3,20}",
            re.IGNORECASE,
        ),
        weight=2.1,
        description="检测到具体微信号/引流账号实体",
    ),
    _SignalRule(
        name="contact_qq_handle",
        category="l1_external_contact",
        pattern=re.compile(
            r"(?:(?<![a-zA-Z0-9])qq|扣扣|企鹅|(?<![a-zA-Z0-9])q群|扣群)\s*(?:号|群)?\s*[:：=]?\s*[1-9]\d{5,11}",
            re.IGNORECASE,
        ),
        weight=2.1,
        description="检测到具体 QQ/群号引流实体",
    ),
    _SignalRule(
        name="contact_tg_handle",
        category="l1_external_contact",
        pattern=re.compile(
            r"(?:telegram|(?<![a-zA-Z0-9])tg|电报|飞机)\s*[:：=@]?\s*@?[a-zA-Z0-9_]{4,24}|t\.me/[a-zA-Z0-9_]{4,}",
            re.IGNORECASE,
        ),
        weight=2.3,
        description="检测到站外 Telegram/电报导流账号",
    ),
    _SignalRule(
        name="contact_cn_mobile",
        category="l1_external_contact",
        pattern=re.compile(
            r"(?<!\d)1[3-9]\d[\s\-*]?\d{4}[\s\-*]?\d{4}(?!\d)"
        ),
        weight=1.7,
        description="检测到 11 位手机号联系方式",
    ),
    _SignalRule(
        name="scam_high_return",
        category="l1_fraud_scam",
        pattern=re.compile(
            r"(?:日赚|月入过万|稳赚不赔|保本高收益|躺赚|内部消息带单|免费刷单|点赞兼职日结|高额返利|返现\d+%)"
        ),
        weight=2.2,
        description="检测到刷单/高收益金融欺诈话术",
    ),
    _SignalRule(
        name="scam_phishing_impersonation",
        category="l1_fraud_scam",
        pattern=re.compile(
            r"(?:验证码发我|提供银行卡密码|点击链接领取退款|官方客服理赔通道|账户即将冻结请立即验证|免费vip|free\s*vip|cash\s*prize|private\s*link)",
            re.IGNORECASE,
        ),
        weight=2.4,
        description="检测到钓鱼/冒充客服或诱导领奖话术",
    ),
    _SignalRule(
        name="inducement_traffic",
        category="l1_ads_lure",
        pattern=re.compile(
            r"(?:看主页简介|主页有惊喜|点头像进群|私信发你|私聊领取|免费领取资料|独家福利|完整版资源|限量名额|扫码进群|加我领取|dm\s*me)",
            re.IGNORECASE,
        ),
        weight=1.45,
        description="检测到站外导流诱导话术",
    ),
    _SignalRule(
        name="black_gray_service",
        category="l1_illegal_service",
        pattern=re.compile(
            r"(?:代开发票|专业办证|代刷流水|出售实名卡|免实名电话卡|外挂辅助包稳|暗网资源)"
        ),
        weight=2.8,
        description="检测到黑灰产违规服务推广",
    ),
)

# 反向负权特征：防误杀（反诈科普、官方通告、新闻报道、正常售后引导）
_BENIGN_SUPPRESSORS: tuple[tuple[re.Pattern[str], float], ...] = (
    (
        re.compile(
            r"(?:反诈提醒|反诈中心|警方提示|民警提醒|谨防上当|切勿轻信|不要相信|揭秘骗局|防骗指南|案例警示|安全科普|防范电信诈骗)"
        ),
        -5.8,
    ),
    (
        re.compile(r"(?:官方客服热线|400-\d{3}-\d{4}|正规渠道|请勿向陌生人转账|不要泄露验证码)"),
        -3.5,
    ),
)


class TextRiskL1Detector(BaseDetector):
    """
    L1 级轻量语义与实体风险分类器（多特征加权 + Sigmoid 概率校准，纯 CPU < 0.3ms/条）：
    填补 L0（精确词库）与 L2（昂贵大模型）之间的关键空档：
    - 识别 L0 词库无法穷举的变体联系方式（微信号/QQ/TG/手机号）、刷单诈骗、钓鱼话术与黑灰产服务；
    - 多特征组合实锤直接打 >= 0.90 短路拦截，省掉 L2 大模型费用；
    - 单一可疑诱导信号打 0.50~0.75 推入灰区，自动触发 L2 大模型结合语境精判；
    - 内置反诈/防骗/警示负权重，防止科普与新闻内容被误杀。
    """

    name = "l1_text_classifier"
    tier = "L1"

    def __init__(
        self,
        whitelist_phrases: list[str] | None = None,
        bias: float = -1.25,
        emit_threshold: float = 0.45,
    ) -> None:
        self.whitelist_phrases = [p.strip().lower() for p in (whitelist_phrases or []) if p.strip()]
        self.bias = bias
        self.emit_threshold = emit_threshold

    def reload(self, whitelist_phrases: list[str]) -> None:
        self.whitelist_phrases = [p.strip().lower() for p in whitelist_phrases if p.strip()]

    def can_handle(self, asset: Asset) -> bool:
        return asset.modality == Modality.TEXT and bool(asset.normalized_text or asset.text)

    async def detect(self, asset: Asset) -> list[RiskHit]:
        raw_text = asset.text or ""
        norm_text = asset.normalized_text or raw_text
        combined = f"{raw_text}\n{norm_text}"
        lowered = combined.lower()

        # 命中明确白名单上下文直接降噪放行
        if any(wp in lowered for wp in self.whitelist_phrases):
            return []

        logit = self.bias
        matched: list[_SignalRule] = []
        for rule in _SIGNAL_RULES:
            if rule.pattern.search(combined):
                logit += rule.weight
                matched.append(rule)

        if not matched:
            return []

        # 组合共现加权（例如“诱导话术 + 具体联系方式”属于典型高危导流）
        cats = {r.category for r in matched}
        if len(matched) >= 2:
            logit += 0.9
        if "l1_external_contact" in cats and ("l1_ads_lure" in cats or "l1_fraud_scam" in cats):
            logit += 1.2

        # 反诈科普等良性上下文负权抑制（防止误杀）
        for pattern, neg_weight in _BENIGN_SUPPRESSORS:
            if pattern.search(combined):
                logit += neg_weight

        # Sigmoid 映射到 (0, 1)
        prob = 1.0 / (1.0 + math.exp(-max(-12.0, min(12.0, logit))))
        prob = round(prob, 4)
        if prob < self.emit_threshold:
            return []

        primary = max(matched, key=lambda r: r.weight)
        reasons = "；".join(r.description for r in matched[:3])
        return [
            RiskHit(
                detector=self.name,
                tier=self.tier,
                asset_id=asset.asset_id,
                source_path=asset.source_path,
                category=primary.category,
                score=prob,
                reason=f"L1 语义实体模型命中（{reasons}，置信度 {prob:.2f}）",
            )
        ]
