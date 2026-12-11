"""本地买家隐私（PII / GDPR）确定性脱敏中间件：调用外部 LLM 或推送群卡片前强制脱敏。"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_AMZ_ORDER_RE = re.compile(r"\b\d{3}-\d{7}-\d{7}\b")
_PLATFORM_ORDER_RE = re.compile(r"\b(?:ERP|PO|TTS|SHP|RMA)[A-Z0-9-]{6,}\b")
_PHONE_RE = re.compile(r"(?<!\d)(?:\+\d{1,3}[\s.-]?)?(?:\(?\d{2,4}\)?[\s.-]?){2,4}\d{3,4}(?!\d)")
_JP_POSTAL_RE = re.compile(r"〒?\s?\d{3}-\d{4}")
_STREET_ADDR_RE = re.compile(
    r"\b\d{1,5}\s+[A-Za-z0-9.\s]{2,35}\b"
    r"(?:Street|St\.?|Road|Rd\.?|Avenue|Ave\.?|Drive|Dr\.?|Boulevard|Blvd\.?|Lane|Ln\.?|Straße|Str\.?)\b",
    re.IGNORECASE,
)
_SIGN_NAME_RE = re.compile(
    r"(?:Best(?:\s+regards)?|Regards|Sincerely|Thanks|"
    r"Mit freundlichen Grüßen|よろしくお願いいたします)"
    r"[,，\s\n]+([A-Z][a-z]+(?:\s+[A-Z][a-z]+)?)"
)

_KNOWN_FIELD_META: tuple[tuple[str, str, str], ...] = (
    ("buyer_email", "BUYER_EMAIL", "email"),
    ("email", "BUYER_EMAIL", "email"),
    ("phone", "BUYER_PHONE", "phone"),
    ("buyer_phone", "BUYER_PHONE", "phone"),
    ("address", "BUYER_ADDRESS", "address"),
    ("address_line1", "BUYER_ADDRESS", "address"),
    ("buyer_name", "BUYER_NAME", "name"),
    ("platform_order_no", "ORDER_ID", "order_id"),
    ("global_order_no", "ORDER_ID", "order_id"),
    ("order_id", "ORDER_ID", "order_id"),
    ("tracking_no", "TRACKING_NO", "tracking"),
)


@dataclass
class PiiRedactionResult:
    """脱敏结果：包含脱敏文本、本地还原映射表与分类拦截计数。"""

    redacted_text: str
    mapping: dict[str, str] = field(default_factory=dict)
    redacted_counts: dict[str, int] = field(default_factory=dict)

    @property
    def has_pii(self) -> bool:
        return bool(self.mapping)


def redact_pii(text: str, known_fields: dict[str, str] | None = None) -> PiiRedactionResult:
    """对买家消息执行本地确定性 PII 脱敏，返回脱敏后文本及本地还原映射。"""
    if not text:
        return PiiRedactionResult(redacted_text="", mapping={}, redacted_counts={})

    working = text
    mapping: dict[str, str] = {}
    counts: dict[str, int] = {}
    reverse_map: dict[str, str] = {}

    def _alloc(prefix: str, count_key: str, raw_val: str) -> str:
        clean = raw_val.strip()
        if clean in reverse_map:
            return reverse_map[clean]
        idx = sum(1 for k in mapping if k.startswith(f"[{prefix}_")) + 1
        token = f"[{prefix}_{idx}]"
        mapping[token] = clean
        reverse_map[clean] = token
        counts[count_key] = counts.get(count_key, 0) + 1
        return token

    # 1. 优先脱敏订单/ERP 已知精确字段（按长度降序避免子串截断）
    if known_fields:
        candidates: list[tuple[str, str, str]] = []
        for field_name, prefix, count_key in _KNOWN_FIELD_META:
            val = str(known_fields.get(field_name) or "").strip()
            if len(val) >= 2:
                candidates.append((val, prefix, count_key))
        candidates.sort(key=lambda item: len(item[0]), reverse=True)
        for val, prefix, count_key in candidates:
            pattern = re.compile(re.escape(val), re.IGNORECASE)
            if pattern.search(working):
                token = _alloc(prefix, count_key, val)
                working = pattern.sub(token, working)

    # 2. 正则扫描剩余自由文本中的 PII
    regex_rules: tuple[tuple[re.Pattern[str], str, str, int], ...] = (
        (_EMAIL_RE, "BUYER_EMAIL", "email", 0),
        (_AMZ_ORDER_RE, "ORDER_ID", "order_id", 0),
        (_PLATFORM_ORDER_RE, "ORDER_ID", "order_id", 0),
        (_STREET_ADDR_RE, "BUYER_ADDRESS", "address", 0),
        (_JP_POSTAL_RE, "BUYER_ADDRESS", "address", 0),
        (_SIGN_NAME_RE, "BUYER_NAME", "name", 1),
    )
    for regex, prefix, count_key, group_idx in regex_rules:

        def _sub(
            match: re.Match[str], p: str = prefix, ck: str = count_key, gi: int = group_idx
        ) -> str:
            target = match.group(gi)
            if target.startswith("[") and target.endswith("]"):
                return match.group(0)
            tok = _alloc(p, ck, target)
            if gi == 0:
                return tok
            return match.group(0).replace(target, tok, 1)

        working = regex.sub(_sub, working)

    # 3. 国际电话号码（至少 8 位数字，排除已生成的占位符）
    def _phone_sub(match: re.Match[str]) -> str:
        raw = match.group(0)
        digits = sum(ch.isdigit() for ch in raw)
        if digits < 8:
            return raw
        return _alloc("BUYER_PHONE", "phone", raw)

    working = _PHONE_RE.sub(_phone_sub, working)

    return PiiRedactionResult(
        redacted_text=working,
        mapping=mapping,
        redacted_counts=counts,
    )


def restore_pii(text: str, mapping: dict[str, str]) -> str:
    """仅在本地运营复核或复制发送前还原占位符，严禁将还原结果发往外部 LLM。"""
    restored = text
    for placeholder, raw_val in mapping.items():
        restored = restored.replace(placeholder, raw_val)
    return restored


def contains_raw_pii(text: str, mapping: dict[str, str]) -> list[str]:
    """检测文本中是否仍残留未脱敏的原始 PII（用于调用 LLM 前硬断言）。"""
    if not text or not mapping:
        return []
    leaked: list[str] = []
    lowered = text.lower()
    for raw_val in mapping.values():
        clean = raw_val.strip()
        if len(clean) >= 3 and clean.lower() in lowered:
            leaked.append(clean)
    return leaked
