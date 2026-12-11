"""FBA 断货预警飞书 Card JSON 2.0 卡片构造与群机器人推送服务（默认 dry_run=True）。"""

from __future__ import annotations

from typing import Any

from shared.config import WorkspaceSettings, get_settings
from shared.domain_rules.guards import to_simplified_chinese
from shared.feishu_push.app_bot import FeishuAppBot
from shared.feishu_push.webhook import send_webhook_card


def _md(content: str) -> dict[str, Any]:
    return {"tag": "markdown", "content": content}


def _kpi_col(content: str) -> dict[str, Any]:
    return {
        "tag": "column",
        "width": "weighted",
        "weight": 1,
        "vertical_align": "top",
        "elements": [_md(content)],
    }


def build_forecast_card(
    run: dict[str, Any],
    *,
    workbench_url: str = "http://localhost:8100/fba-stock-alert",
    dry_run: bool = True,
) -> dict[str, Any]:
    """构造飞书 Card JSON 2.0 交互卡片结构（标题含 FBA，兼容关键词与签名机器人）。"""
    items: list[dict[str, Any]] = list(run.get("items") or [])
    counts = {
        risk: sum(1 for item in items if item.get("risk") == risk)
        for risk in ("out", "shortage", "same_day", "reorder", "review", "no_demand", "normal")
    }
    total_units = sum(
        int(item["purchase"]["units"] or 0)
        for item in items
        if (item.get("purchase") or {}).get("units")
    )

    if counts["out"] > 0:
        header_template = "red"
    elif counts["shortage"] > 0 or counts["same_day"] > 0:
        header_template = "orange"
    elif counts["reorder"] > 0:
        header_template = "blue"
    else:
        header_template = "green"

    flagged = [
        item
        for item in items
        if item.get("risk") in {"out", "shortage", "same_day", "reorder", "review"}
    ]

    store = str(run.get("store") or "Amazon")
    account = str(run.get("account") or "").strip()
    snapshot_date = str(run.get("snapshot_date") or "")
    tz_name = str(run.get("timezone") or "")
    source_tag = (
        "ERP 实时同步"
        if run.get("source") == "erp"
        else ("Mock 演示" if run.get("source") == "mock" else "工作簿推演")
    )
    subtitle_parts = [
        p for p in (account, store, f"快照 {snapshot_date}", tz_name, source_tag) if p
    ]

    elements: list[dict[str, Any]] = [
        {
            "tag": "column_set",
            "flex_mode": "bisect",
            "background_style": "grey",
            "horizontal_spacing": "8px",
            "columns": [
                _kpi_col(f"**🔴 库存已耗尽**\n<font color='red'>{counts['out']} 个</font>"),
                _kpi_col(f"**🟠 预计缺货**\n<font color='orange'>{counts['shortage']} 个</font>"),
                _kpi_col(f"**🟡 同日到货风险**\n{counts['same_day']} 个"),
                _kpi_col(f"**🛒 建议采购总量**\n<font color='blue'>{total_units} 件</font>"),
            ],
        },
        {"tag": "hr"},
    ]

    if not flagged:
        elements.append(_md("✅ 当前所有在售 SKU 库存充足，暂无缺货或补货风险。"))
    else:
        lines: list[str] = []
        for idx, item in enumerate(flagged[:10], start=1):
            sku = str(item.get("sku") or "")
            name = to_simplified_chinese(str(item.get("name") or "").strip())
            risk_label = str(item.get("risk_label") or "")
            avail = item.get("available", 0)
            inbound = item.get("inbound_total", 0)
            demand = item.get("daily_demand")
            demand_txt = f"{float(demand):.2f}/天" if demand is not None else "待确认"
            gap_date = item.get("first_gap_date") or item.get("same_day_date") or "预测期内无缺口"
            purchase = item.get("purchase") or {}
            units = purchase.get("units")
            order_txt = f"建议采购 **{units} 件**" if units else "暂无需采购"
            deadline = purchase.get("latest_order_date")
            if deadline:
                order_txt += f"（最晚下单 {deadline}）"
            action = to_simplified_chinese(str((item.get("guidance") or {}).get("action") or ""))
            color = "red" if item.get("risk") in {"out", "shortage"} else "orange"
            title_line = f"**{idx}. {sku}**" + (f" · {name}" if name and name != sku else "")
            lines.append(
                f"{title_line}\n"
                f"<font color='{color}'>{risk_label}</font> · "
                f"可售 **{avail}** 件 · 在途 **{inbound}** 件 · "
                f"日均 **{demand_txt}** · 风险日 **{gap_date}**\n"
                f"{order_txt} · {action}"
            )
        elements.append(_md("\n\n".join(lines)))
        if len(flagged) > 10:
            elements.append(
                _md(
                    f"<font color='grey'>📋 其余 {len(flagged) - 10} 个预警 SKU "
                    "请前往工作台查看完整推演与 30 天库存曲线。</font>"
                )
            )

    mode_txt = "DRY-RUN 预览模式（未外发）" if dry_run else "实时预警推送"
    elements.extend(
        [
            {"tag": "hr"},
            _md(
                f"<font color='grey'>🛡️ {mode_txt} · "
                f"[打开 FBA 断货预警工作台]({workbench_url})</font>"
            ),
        ]
    )

    return {
        "schema": "2.0",
        "config": {"wide_screen_mode": True, "update_multi": True},
        "header": {
            "title": {"tag": "plain_text", "content": f"📦 FBA 断货预警与补货建议 · {store}"},
            "subtitle": {"tag": "plain_text", "content": " · ".join(subtitle_parts)},
            "template": header_template,
        },
        "body": {
            "direction": "vertical",
            "padding": "12px 12px 12px 12px",
            "elements": elements,
        },
    }


def build_forecast_text_summary(run: dict[str, Any]) -> str:
    """生成纯文本版 FBA 断货预警摘要（便于群文本预览与复制）。"""
    items: list[dict[str, Any]] = list(run.get("items") or [])
    counts = {
        r: sum(1 for x in items if x.get("risk") == r)
        for r in ("out", "shortage", "same_day", "reorder")
    }
    lines = [
        f"【FBA 断货预警】{run.get('account') or ''} {run.get('store') or ''} · "
        f"快照 {run.get('snapshot_date')}",
        f"库存已耗尽 {counts['out']} 个 | 预计缺货 {counts['shortage']} 个 | "
        f"同日到货风险 {counts['same_day']} 个 | 计划补货 {counts['reorder']} 个",
    ]
    flagged = [
        x for x in items if x.get("risk") in {"out", "shortage", "same_day", "reorder", "review"}
    ]
    for row in flagged[:10]:
        pu = (row.get("purchase") or {}).get("units")
        pu_txt = f"建议补货 {pu} 件" if pu else "待核对/暂不采购"
        lines.append(
            f"- {row.get('sku')} · {row.get('risk_label')} · "
            f"可售 {row.get('available')} 件 · {pu_txt}"
        )
    if len(flagged) > 10:
        lines.append(f"其余 {len(flagged) - 10} 个 SKU 请查看 FBA 工作台明细。")
    return "\n".join(lines)


def get_feishu_channel_status(settings: WorkspaceSettings | None = None) -> dict[str, Any]:
    """返回脱敏后的飞书通道配置状态（绝不返回完整密钥或 Webhook URL）。"""
    ws = settings or get_settings()
    webhook_url = ws.fba_feishu_webhook_url.strip()
    webhook_masked = ""
    if webhook_url:
        tail = webhook_url[-6:] if len(webhook_url) >= 6 else "***"
        webhook_masked = f"https://open.feishu.cn/open-apis/bot/v2/hook/****{tail}"
    app_ok = bool(ws.feishu_app_id.strip() and ws.feishu_app_secret.strip())
    chat_ok = bool((ws.fba_feishu_chat_id or ws.feishu_chat_id).strip())
    return {
        "webhook_configured": bool(webhook_url),
        "webhook_secret_configured": bool(ws.fba_feishu_webhook_secret.strip()),
        "webhook_masked": webhook_masked,
        "app_configured": app_ok,
        "chat_id_configured": chat_ok,
        "recommended_transport": "webhook"
        if webhook_url
        else ("app" if app_ok and chat_ok else "webhook"),
    }


def push_forecast_card(
    run: dict[str, Any],
    *,
    transport: str = "auto",
    dry_run: bool = True,
    settings: WorkspaceSettings | None = None,
) -> dict[str, Any]:
    """推送 FBA 断货预警飞书卡片（默认 dry_run=True 仅生成预览）。"""
    ws = settings or get_settings()
    resolved = transport
    if resolved == "auto":
        resolved = "webhook" if ws.fba_feishu_webhook_url.strip() else "app"

    card = build_forecast_card(run, dry_run=dry_run)
    text_summary = build_forecast_text_summary(run)

    if dry_run:
        return {
            "sent": False,
            "dry_run": True,
            "transport": resolved,
            "message": (
                "DRY-RUN 预览模式：已生成飞书 Card JSON 2.0 卡片与摘要，未向外发群发送消息。"
            ),
            "card": card,
            "text_summary": text_summary,
        }

    if resolved == "webhook":
        if not ws.fba_feishu_webhook_url.strip():
            raise ValueError(
                "尚未配置 FBA_FEISHU_WEBHOOK_URL，请先在飞书测试群添加自定义机器人并写入 .env。"
            )
        send_webhook_card(
            card,
            ws.fba_feishu_webhook_url.strip(),
            signing_secret=ws.fba_feishu_webhook_secret.strip(),
            dry_run=False,
        )
        return {
            "sent": True,
            "dry_run": False,
            "transport": "webhook",
            "message": "已通过飞书群自定义机器人推送 FBA 断货预警卡片。",
            "card": card,
            "text_summary": text_summary,
        }

    if resolved == "app":
        chat_id = (ws.fba_feishu_chat_id or ws.feishu_chat_id).strip()
        bot = FeishuAppBot(ws.feishu_app_id, ws.feishu_app_secret)
        bot.send_card({"msg_type": "interactive", "card": card}, chat_id=chat_id, dry_run=False)
        return {
            "sent": True,
            "dry_run": False,
            "transport": "app",
            "message": "已通过飞书企业自建应用机器人推送 FBA 断货预警卡片。",
            "card": card,
            "text_summary": text_summary,
        }

    raise ValueError(f"不支持的飞书推送通道：{transport}")
