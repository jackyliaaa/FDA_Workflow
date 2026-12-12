"""飞书企业自建应用机器人客户端：token 鉴权、群列表查询与卡片发送/更新（默认 dry_run=True）。"""

from __future__ import annotations

import json
import time
from typing import Any

import httpx


class FeishuAppBotError(RuntimeError):
    """飞书企业自建应用机器人调用失败异常。"""


class FeishuAppBot:
    """飞书企业自建应用机器人（通过 App ID / App Secret 换取 tenant_access_token）。"""

    def __init__(
        self,
        app_id: str,
        app_secret: str,
        base_url: str = "https://open.feishu.cn",
        timeout_seconds: float = 10.0,
    ) -> None:
        self.app_id = app_id.strip()
        self.app_secret = app_secret.strip()
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self._cached_token: str = ""
        self._token_expires_at: float = 0.0

    def get_tenant_access_token(self) -> str:
        """获取并缓存 tenant_access_token（按 expire 提前 60 秒刷新）。"""
        if not self.app_id or not self.app_secret:
            raise FeishuAppBotError(
                "FEISHU_APP_ID 或 FEISHU_APP_SECRET 未配置，无法调用飞书企业自建应用机器人。"
            )
        now = time.monotonic()
        if self._cached_token and now < self._token_expires_at:
            return self._cached_token

        resp = httpx.post(
            f"{self.base_url}/open-apis/auth/v3/tenant_access_token/internal",
            json={"app_id": self.app_id, "app_secret": self.app_secret},
            timeout=self.timeout_seconds,
        )
        resp.raise_for_status()
        data = resp.json()
        if data.get("code") != 0:
            raise FeishuAppBotError(
                f"获取飞书 tenant_access_token 失败 (code={data.get('code')}): {data.get('msg')}"
            )
        token = str(data.get("tenant_access_token") or "")
        if not token:
            raise FeishuAppBotError("飞书鉴权接口未返回 tenant_access_token。")
        self._cached_token = token
        self._token_expires_at = now + max(int(data.get("expire", 7200)) - 60, 60)
        return token

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        err_prefix: str = "调用飞书接口失败",
    ) -> dict[str, Any]:
        token = self.get_tenant_access_token()
        resp = httpx.request(
            method,
            f"{self.base_url}{path}",
            params=params,
            headers={"Authorization": f"Bearer {token}"},
            json=json_body,
            timeout=self.timeout_seconds,
        )
        resp.raise_for_status()
        data: dict[str, Any] = resp.json()
        if data.get("code") != 0:
            raise FeishuAppBotError(f"{err_prefix} (code={data.get('code')}): {data.get('msg')}")
        return data

    def list_bot_chats(self, page_size: int = 50) -> list[dict[str, str]]:
        """查询当前应用机器人已加入的群聊列表（用于获取 chat_id）。"""
        data = self._request(
            "GET",
            "/open-apis/im/v1/chats",
            params={"page_size": page_size},
            err_prefix="获取飞书机器人所在群列表失败",
        )
        items = data.get("data", {}).get("items", []) or []
        return [
            {"chat_id": str(it.get("chat_id") or ""), "name": str(it.get("name") or "")}
            for it in items
            if it.get("chat_id")
        ]

    def _send_message(
        self,
        *,
        chat_id: str,
        msg_type: str,
        content_obj: dict[str, Any],
        preview_payload: dict[str, Any],
        dry_run: bool = True,
        receive_id_type: str = "chat_id",
    ) -> dict[str, Any]:
        if dry_run:
            return {
                "sent": False,
                "dry_run": True,
                "message": "dry_run=True：仅返回飞书应用消息预览，未发起真实网络请求。",
                "payload_preview": preview_payload,
            }
        target_chat = chat_id.strip()
        if not target_chat:
            raise FeishuAppBotError("接收方 ID 未配置，无法发送飞书应用消息。")
        data = self._request(
            "POST",
            "/open-apis/im/v1/messages",
            params={"receive_id_type": receive_id_type},
            json_body={
                "receive_id": target_chat,
                "msg_type": msg_type,
                "content": json.dumps(content_obj, ensure_ascii=False),
            },
            err_prefix="飞书应用机器人发送消息失败",
        )
        return {
            "sent": True,
            "dry_run": False,
            "chat_id": target_chat,
            "receive_id_type": receive_id_type,
            "message_id": str(data.get("data", {}).get("message_id") or ""),
            "feishu_response": data,
        }

    def send_card(
        self,
        card_payload: dict[str, Any],
        chat_id: str,
        dry_run: bool = True,
        receive_id_type: str = "chat_id",
    ) -> dict[str, Any]:
        """向指定群或用户发送飞书交互卡片（默认 dry_run=True）。"""
        return self._send_message(
            chat_id=chat_id,
            msg_type="interactive",
            content_obj=card_payload.get("card", card_payload),
            preview_payload=card_payload,
            dry_run=dry_run,
            receive_id_type=receive_id_type,
        )

    def send_text(self, text: str, chat_id: str, dry_run: bool = True) -> dict[str, Any]:
        """向指定群发送飞书纯文本消息（默认 dry_run=True）。"""
        content = {"text": text}
        return self._send_message(
            chat_id=chat_id,
            msg_type="text",
            content_obj=content,
            preview_payload={"msg_type": "text", "content": content},
            dry_run=dry_run,
        )

    def patch_card(
        self, message_id: str, card_payload: dict[str, Any], dry_run: bool = True
    ) -> dict[str, Any]:
        """同步回刷已发送的飞书交互卡片内容（默认 dry_run=True）。"""
        msg_id = message_id.strip()
        if dry_run or not msg_id:
            return {
                "patched": False,
                "dry_run": dry_run,
                "message_id": message_id,
                "message": "dry_run=True 或缺少 message_id：未发起飞书卡片更新请求。",
            }
        data = self._request(
            "PATCH",
            f"/open-apis/im/v1/messages/{msg_id}",
            json_body={
                "content": json.dumps(card_payload.get("card", card_payload), ensure_ascii=False)
            },
            err_prefix="更新飞书卡片失败",
        )
        return {"patched": True, "dry_run": False, "message_id": msg_id, "feishu_response": data}
