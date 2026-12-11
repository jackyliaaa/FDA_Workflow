"""飞书应用机器人长连接（WebSocket）卡片回调服务：监听 card.action.trigger（无需公网域名）。"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import lark_oapi as lark
from lark_oapi.event.callback.model.p2_card_action_trigger import (
    CallBackCard,
    CallBackToast,
    P2CardActionTrigger,
    P2CardActionTriggerResponse,
)

WORKSPACE_ROOT = Path(__file__).resolve().parent.parent.parent
if str(WORKSPACE_ROOT) not in sys.path:
    sys.path.insert(0, str(WORKSPACE_ROOT))

from agents.ad_neg_keywords.decision_store import DecisionStore, process_card_action  # noqa: E402
from shared.config import get_settings  # noqa: E402


def handle_card_action(data: P2CardActionTrigger) -> P2CardActionTriggerResponse:
    """处理飞书 Card JSON 2.0 回调事件并返回 Toast 与最新卡片结构。"""
    settings = get_settings()
    action_value: dict[str, Any] = (
        dict(data.event.action.value)
        if data.event and data.event.action and isinstance(data.event.action.value, dict)
        else {}
    )
    op = getattr(data.event, "operator", None)
    oid = str(getattr(op, "open_id", "") or "").strip()
    uid = str(getattr(op, "user_id", "") or "").strip()
    op_name = f"运营({oid[-6:]})" if oid else (f"运营({uid})" if uid else "运营")

    toast_info, updated_card = process_card_action(
        action_value=action_value,
        operator_name=op_name,
        operator_open_id=oid,
        store=DecisionStore(),
        dry_run=settings.default_dry_run,
    )
    resp = P2CardActionTriggerResponse()
    toast = CallBackToast()
    toast.type, toast.content = toast_info.get("type", "info"), toast_info.get("content", "已处理")
    resp.toast = toast
    if updated_card is not None:
        cb_card = CallBackCard()
        cb_card.type, cb_card.data = "raw", updated_card.get("card", updated_card)
        resp.card = cb_card
    return resp


def main() -> None:
    s = get_settings()
    if not s.feishu_app_id or not s.feishu_app_secret:
        raise RuntimeError(
            "FEISHU_APP_ID 或 FEISHU_APP_SECRET 未配置，无法启动飞书长连接回调服务。"
        )
    handler = (
        lark.EventDispatcherHandler.builder("", "")
        .register_p2_card_action_trigger(handle_card_action)
        .build()
    )
    print(
        f"[Feishu Callback] 正在启动长连接监听 card.action.trigger (app_id={s.feishu_app_id})...",
        flush=True,
    )
    lark.ws.Client(
        s.feishu_app_id, s.feishu_app_secret, event_handler=handler, log_level=lark.LogLevel.INFO
    ).start()


if __name__ == "__main__":
    main()
