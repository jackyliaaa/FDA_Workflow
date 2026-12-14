"""飞书 Card JSON 2.0 卡片构造器（仅保留主管私聊二级审批卡片）。"""

from __future__ import annotations

from typing import Any


def _md(content: str) -> dict[str, Any]:
    return {"tag": "markdown", "content": content}


def _action_btn(label: str, btn_type: str, value: dict[str, str]) -> dict[str, Any]:
    return {
        "tag": "column",
        "width": "auto",
        "vertical_align": "center",
        "elements": [
            {
                "tag": "button",
                "text": {"tag": "plain_text", "content": label},
                "type": btn_type,
                "size": "small",
                "behaviors": [{"type": "callback", "value": value}],
            }
        ],
    }


def _card_shell(
    title: str, subtitle: str, template: str, elements: list[dict[str, Any]]
) -> dict[str, Any]:
    return {
        "msg_type": "interactive",
        "card": {
            "schema": "2.0",
            "config": {"wide_screen_mode": True, "update_multi": True},
            "header": {
                "title": {"tag": "plain_text", "content": title},
                "subtitle": {"tag": "plain_text", "content": subtitle},
                "template": template,
            },
            "body": {
                "direction": "vertical",
                "padding": "12px 12px 12px 12px",
                "elements": elements,
            },
        },
    }


def build_escalation_feishu_card(esc: dict[str, Any]) -> dict[str, Any]:
    """构造转交广告主管二级审批的飞书可交互卡片。"""
    esc_id = str(esc.get("id") or "")
    site = str(esc.get("site") or "US").upper()
    store_id = str(esc.get("store_id") or "default")
    act_labels = {
        "approve": "确认否词",
        "approve_bid_down": "确认降价",
        "approve_harvest": "确认提词",
    }
    act_label = act_labels.get(str(esc.get("action") or ""), str(esc.get("action") or ""))
    mgr_oid = str(esc.get("assigned_manager_open_id") or "").strip()
    mgr_name = str(esc.get("assigned_manager_name") or "广告主管")
    status = str(esc.get("status") or "pending").strip().lower()
    elements: list[dict[str, Any]] = []
    if mgr_oid:
        elements.append(_md(f"待审批主管：<at id={mgr_oid}></at>（{mgr_name}）"))
    elements.append(
        _md(
            f"**申请人**：{esc.get('requester_name', '网页端运营')} · "
            f"**站点/店铺**：{site} / {store_id}\n"
            f"**申请动作**：{act_label} · **搜索词**：`{esc.get('search_term', '')}`\n"
            f"**ASIN / 活动**：{esc.get('asin') or '-'} / {esc.get('campaign_id') or '-'}\n"
            f"<font color='orange'>**拦截原因**：{esc.get('blocked_reason', '')}</font>"
        )
    )
    template = "orange"
    if status == "approved":
        template = "green"
        rev = str(esc.get("reviewer_name") or mgr_name)
        dec_id = esc.get("decision_id")
        dec_txt = f"（决策 #{dec_id}）" if dec_id else ""
        elements.append(_md(f"<font color='green'>✅ 主管 {rev} 已批准通过{dec_txt}</font>"))
    elif status == "rejected":
        template = "red"
        rev = str(esc.get("reviewer_name") or mgr_name)
        elements.append(_md(f"<font color='red'>❌ 主管 {rev} 已驳回该转交申请</font>"))
    else:
        elements.append(
            {
                "tag": "column_set",
                "flex_mode": "none",
                "horizontal_spacing": "8px",
                "columns": [
                    _action_btn(
                        "✅ 主管批准通过",
                        "primary",
                        {"action": "escalation_approve", "escalation_id": esc_id, "site": site},
                    ),
                    _action_btn(
                        "❌ 主管驳回",
                        "danger",
                        {"action": "escalation_reject", "escalation_id": esc_id, "site": site},
                    ),
                ],
            }
        )
    return _card_shell(
        f"⚠️ PPC 二级审批转交单 #{esc_id}（{site}站）",
        f"运营 {esc.get('requester_name', '')} 权限受限，需主管审批确认",
        template,
        elements,
    )
