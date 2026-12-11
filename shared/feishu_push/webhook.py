"""飞书群自定义机器人，默认只生成卡片请求预览。"""

import base64
import hmac
import re
import time
from typing import Any

import httpx


def send_webhook_card(
    card: dict[str, Any],
    webhook_url: str,
    *,
    signing_secret: str = "",
    dry_run: bool = True,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"msg_type": "interactive", "card": card}
    if dry_run:
        return {"dry_run": True, "payload": payload}
    if not re.fullmatch(r"https://open\.feishu\.cn/open-apis/bot/v2/hook/[\w-]+", webhook_url):
        raise ValueError("请配置有效的飞书群自定义机器人 Webhook")
    if signing_secret:
        timestamp = str(int(time.time()))
        digest = hmac.digest(f"{timestamp}\n{signing_secret}".encode(), b"", "sha256")
        payload.update(timestamp=timestamp, sign=base64.b64encode(digest).decode())
    try:
        response = httpx.post(webhook_url, json=payload, timeout=10.0, follow_redirects=False)
        response.raise_for_status()
        result = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise ValueError("飞书群机器人请求失败，请检查网络和 Webhook 配置") from exc
    if not isinstance(result, dict) or result.get("code", result.get("StatusCode")) != 0:
        raise ValueError("飞书群机器人拒绝了请求，请检查签名、关键词或群配置")
    return {"dry_run": False, "sent": True}
