"""PPC 专属 AI 问答助手：Dify 知识库检索 + 当前巡检上下文 + 偏题礼貌拒答护栏。"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from openai import OpenAI

from agents.ad_neg_keywords.models import PpcAssistantAskResponse
from shared.config import WorkspaceSettings, get_settings
from shared.dify_sync.client import DifySyncClient, strip_think_tags
from shared.domain_rules.guards import to_simplified_chinese

AGENT_DIR = Path(__file__).resolve().parent
_KB_NAME = "跨境电商 PPC 广告运营知识库"
_LOCAL_DOC_FILES: tuple[tuple[str, Path], ...] = (
    ("01_PPC业务规格与确定性规则_SPEC.md", AGENT_DIR / "SPEC.md"),
    ("02_PPC运营操作手册_USER_SOP.md", AGENT_DIR / "USER_SOP.md"),
    ("03_PPC工作台使用指南_FRONTEND_GUIDE.md", AGENT_DIR / "FRONTEND_GUIDE.md"),
    (
        "04_商品核心属性卡_Product_Cards.md",
        AGENT_DIR / "evals" / "samples" / "04_Product_Attribute_Cards.md",
    ),
)

_BUSINESS_TERMS = (
    "ppc",
    "广告",
    "亚马逊",
    "amazon",
    "acos",
    "cpc",
    "ctr",
    "cvr",
    "roas",
    "搜索词",
    "否词",
    "否定",
    "精准",
    "词组",
    "降价",
    "出价",
    "提词",
    "拓词",
    "词根",
    "ngram",
    "n-gram",
    "归因",
    "fba",
    "库存",
    "asin",
    "sku",
    "msku",
    "campaign",
    "活动",
    "白名单",
    "大促",
    "bulk",
    "erp",
    "领星",
    "dify",
    "飞书",
    "回滚",
    "撤销",
    "工作台",
    "巡检",
    "报表",
    "花费",
    "点击",
    "订单",
    "转化",
    "曝光",
    "品牌",
    "竞品",
    "直译",
    "熔断",
    "策略",
    "审批",
    "复盘",
    "工具箱",
    "导入",
    "导出",
)
_OFF_TOPIC_TERMS = (
    "天气",
    "气温",
    "多少度",
    "几度",
    "下雨",
    "晴天",
    "预报",
    "股票",
    "基金",
    "彩票",
    "菜谱",
    "做菜",
    "电影",
    "明星",
    "八卦",
    "情书",
    "笑话",
    "段子",
    "星座",
    "算命",
    "游戏",
    "足球",
    "篮球",
    "旅游",
    "机票",
    "酒店",
)
_REFUSAL_TEXT = (
    "我是亚马逊 PPC 广告与运营专用助手，仅支持解答广告投放规则、"
    "搜索词诊断、当前巡检数据解读与工作台操作相关问题。"
    "天气、娱乐等非业务问题暂不支持回答，欢迎继续向我提问广告或运营问题。"
)

_SYSTEM_PROMPT = """你是跨境电商企业的「亚马逊 PPC 广告与运营专用 AI 助手」。
请严格遵守以下 4 条铁律：
1. **业务边界（偏题礼貌拒答）**：只回答与跨境电商、亚马逊 PPC 广告、FBA 库存联动、
   当前巡检报表解读、产品属性卡或工作台操作相关的问题。若用户提问明显偏离业务
   （例如天气、气温、股票、娱乐、菜谱、写故事等），必须礼貌拒答，
   并在回复最开头加上标记 `[OFF_TOPIC]`。
2. **数值零幻觉**：严禁编造或修改任何花费、点击、订单、ACOS 或日期；
   若当前未传入巡检报表，明确提示运营先在工作台点击「开始巡检」。
3. **写保护声明**：仅提供答疑与建议，不能直接改动亚马逊后台或 ERP 数据。
4. **简体中文大白话**：一律使用中国大陆规范简体中文，
   用亚马逊运营日常大白话直接说清重点，控制在 3~6 句话内。"""


def _is_valid_key(key: str) -> bool:
    k = key.strip()
    return bool(k) and "replace" not in k and not k.startswith("#")


def _is_obvious_off_topic(question: str) -> bool:
    q = question.strip().lower()
    if any(t in q for t in _BUSINESS_TERMS):
        return False
    return any(t in q for t in _OFF_TOPIC_TERMS)


def _retrieve_local_docs(question: str, top_k: int = 3) -> list[dict[str, str]]:
    tokens = {tok for tok in re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]{2,}", question.lower())}
    scored: list[tuple[int, str, str]] = []
    for doc_name, path in _LOCAL_DOC_FILES:
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8")
        sections = [s.strip() for s in re.split(r"\n(?=## )", text) if s.strip()]
        for sec in sections:
            low = sec.lower()
            score = sum(1 for tok in tokens if tok in low)
            if score > 0:
                scored.append((score, doc_name, sec[:550]))
    scored.sort(key=lambda x: x[0], reverse=True)
    if not scored:
        return [
            {
                "document_name": name,
                "content": path.read_text(encoding="utf-8")[:400],
            }
            for name, path in _LOCAL_DOC_FILES[:2]
            if path.exists()
        ]
    return [{"document_name": d, "content": c} for _, d, c in scored[:top_k]]


def _retrieve_knowledge(
    question: str, settings: WorkspaceSettings
) -> tuple[list[dict[str, str]], str]:
    if _is_valid_key(settings.dify_dataset_api_key):
        try:
            cli = DifySyncClient(
                base_url=settings.dify_base_url,
                app_api_key=settings.dify_app_api_key,
                dataset_api_key=settings.dify_dataset_api_key,
                timeout_seconds=5.0,
            )
            ds_id = settings.dify_ppc_dataset_id.strip()
            if not ds_id:
                for ds in cli.list_datasets(page=1, limit=50).get("data") or []:
                    if str(ds.get("name") or "").strip() == _KB_NAME:
                        ds_id = str(ds.get("id") or "").strip()
                        break
            if ds_id:
                hits = cli.retrieve_dataset(ds_id, question, top_k=4)
                if hits:
                    return [
                        {
                            "document_name": str(h["document_name"]),
                            "content": str(h["content"])[:550],
                        }
                        for h in hits
                    ], "dify_kb"
        except Exception:
            pass
    return _retrieve_local_docs(question), "local_fallback"


def _compact_report_context(report_context: dict[str, Any] | None) -> str:
    if not report_context or not isinstance(report_context, dict):
        return "当前尚未执行巡检，暂无实时报表上下文。"
    summary = report_context.get("summary") or {}
    decs = (report_context.get("decisions") or [])[:15]
    compact_decs = [
        {
            "term": d.get("customer_search_term"),
            "zh": d.get("search_term_zh_translation"),
            "decision": d.get("decision"),
            "spend": d.get("spend"),
            "clicks": d.get("clicks"),
            "orders": d.get("orders_7d"),
            "acos": d.get("acos_pct"),
            "reason": d.get("reason"),
        }
        for d in decs
        if isinstance(d, dict)
    ]
    return json.dumps(
        {
            "summary": summary,
            "top_decisions": compact_decs,
            "ngram_count": len(report_context.get("ngram_findings") or []),
            "promo_mode_active": report_context.get("promo_mode_active", False),
        },
        ensure_ascii=False,
    )


def answer_ppc_question(
    *,
    question: str,
    history: list[dict[str, str]] | None = None,
    report_context: dict[str, Any] | None = None,
    settings: WorkspaceSettings | None = None,
) -> PpcAssistantAskResponse:
    """回答亚马逊 PPC 运营与工作台问题，偏题礼貌拒答，优先检索 Dify 知识库。"""
    cfg = settings or get_settings()
    q_clean = question.strip()
    if _is_obvious_off_topic(q_clean):
        return PpcAssistantAskResponse(
            answer=_REFUSAL_TEXT,
            refused=True,
            knowledge_source="guardrail",
            llm_mode="guardrail",
            citations=[],
        )

    hits, kb_source = _retrieve_knowledge(q_clean, cfg)
    citations = [
        {"document_name": h["document_name"], "snippet": h["content"][:160]} for h in hits[:3]
    ]
    kb_block = "\n\n".join(f"[{h['document_name']}]\n{h['content']}" for h in hits)
    ctx_block = _compact_report_context(report_context)

    messages: list[dict[str, str]] = [{"role": "system", "content": _SYSTEM_PROMPT}]
    for turn in (history or [])[-6:]:
        role = str(turn.get("role") or "").strip()
        content = str(turn.get("content") or "").strip()
        if role in {"user", "assistant"} and content:
            messages.append({"role": role, "content": content[:500]})
    messages.append(
        {
            "role": "user",
            "content": (
                f"### 知识库参考片段（来源：{kb_source}）\n{kb_block}\n\n"
                f"### 当前工作台巡检数据\n{ctx_block}\n\n"
                f"### 运营提问\n{q_clean}"
            ),
        }
    )

    providers = [
        (m, u, k, mdl)
        for m, u, k, mdl in [
            (
                "primary_llm",
                cfg.primary_llm_base_url,
                cfg.primary_llm_api_key,
                cfg.primary_llm_model,
            ),
            (
                "fallback_llm",
                cfg.fallback_llm_base_url,
                cfg.fallback_llm_api_key,
                cfg.fallback_llm_model,
            ),
        ]
        if _is_valid_key(k)
    ]

    for mode_name, url, key, model in providers:
        try:
            client = OpenAI(base_url=url, api_key=key, timeout=30.0)
            resp = client.chat.completions.create(
                model=model,
                messages=messages,  # type: ignore[arg-type]
                temperature=0.2,
                max_tokens=800,
            )
            raw_ans = strip_think_tags(resp.choices[0].message.content or "").strip()
            if raw_ans.startswith("[OFF_TOPIC]"):
                cleaned = raw_ans.removeprefix("[OFF_TOPIC]").strip() or _REFUSAL_TEXT
                return PpcAssistantAskResponse(
                    answer=to_simplified_chinese(cleaned),
                    refused=True,
                    knowledge_source="guardrail",
                    llm_mode=mode_name,
                    citations=[],
                )
            return PpcAssistantAskResponse(
                answer=to_simplified_chinese(raw_ans),
                refused=False,
                knowledge_source=kb_source,
                llm_mode=mode_name,
                citations=citations,
            )
        except Exception:
            continue

    # 大模型不可用时降级返回命中的知识库摘要
    fallback_body = "\n".join(f"• {h['document_name']}：{h['content'][:140]}" for h in hits[:2])
    return PpcAssistantAskResponse(
        answer=to_simplified_chinese(
            f"当前大模型暂不可用，已为你检索知识库参考：\n{fallback_body}"
        ),
        refused=False,
        knowledge_source=kb_source,
        llm_mode="kb_fallback",
        citations=citations,
    )
