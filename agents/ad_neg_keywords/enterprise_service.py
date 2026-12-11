"""企业级策略配置、大促模式、RBAC 权限、多群路由、ROI 复盘与运维告警服务。"""

from __future__ import annotations

import csv
import io
import json
import re
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from pydantic import BaseModel, Field, field_validator

from agents.ad_neg_keywords.db import PpcEnterpriseDB
from agents.ad_neg_keywords.models import InspectionThresholds
from shared.config import get_settings
from shared.domain_rules.guards import escape_csv_formula
from shared.feishu_push.app_bot import FeishuAppBot

EVALS_DIR = Path(__file__).resolve().parent / "evals"


class StrategyConfigModel(BaseModel):
    promo_mode_enabled: bool = False
    attribution_delay_days: int = Field(default=3, ge=1, le=14)
    min_clicks: int = Field(default=10, ge=1, le=100)
    min_harvest_orders: int = Field(default=3, ge=1, le=50)
    harvest_max_acos_pct: Decimal = Field(default=Decimal("15.00"))
    bid_down_warning_ratio: Decimal = Field(default=Decimal("0.85"))
    default_bid_down_pct: Decimal = Field(default=Decimal("-15"))
    default_target_acos_pct: Decimal = Field(default=Decimal("25.00"))
    spend_stop_multiplier: Decimal = Field(default=Decimal("1.0"), ge=Decimal("0"))
    harvest_isolation_enabled: bool = False
    breaker_spend_share_pct: Decimal = Field(default=Decimal("25.00"))
    breaker_max_bid_down_pct: Decimal = Field(default=Decimal("30.00"))
    strategy_preset: str = "balanced"
    whitelist_cooldown_days: int = Field(default=14, ge=1, le=90)
    low_inventory_guard_enabled: bool = True
    updated_by: str = "system"


class ScheduleConfigModel(BaseModel):
    enabled: bool = True
    run_time: str = "08:30"
    timezone: str = "Asia/Shanghai"
    sites: list[str] = Field(default_factory=lambda: ["US", "DE", "JP"])
    erp_mode: str = "live"
    use_llm: bool = True
    live_push: bool = False
    updated_by: str = "system"

    @field_validator("run_time")
    @classmethod
    def _val_time(cls, v: str) -> str:
        m = re.match(r"^(\d{1,2}):(\d{2})$", v.strip())
        if not m or not (0 <= int(m.group(1)) <= 23 and 0 <= int(m.group(2)) <= 59):
            raise ValueError("执行时间格式必须为 HH:MM（如 08:30）")
        return f"{int(m.group(1)):02d}:{int(m.group(2)):02d}"

    @field_validator("timezone")
    @classmethod
    def _val_tz(cls, v: str) -> str:
        try:
            ZoneInfo(v.strip())
        except (ZoneInfoNotFoundError, Exception) as exc:
            raise ValueError(f"无效时区 '{v}'，请使用标准 IANA 时区（如 Asia/Shanghai）") from exc
        return v.strip()

    @field_validator("sites")
    @classmethod
    def _val_sites(cls, v: list[str]) -> list[str]:
        cleaned = [s.strip().upper() for s in v if s.strip() in {"US", "DE", "JP"}]
        if not cleaned:
            raise ValueError("至少选择一个巡检站点（US / DE / JP）")
        return list(dict.fromkeys(cleaned))


class RoutingRuleRequest(BaseModel):
    store_id: str = "default"
    site: str
    scope_key: str = "*"
    owner_name: str
    owner_open_id: str = ""
    feishu_chat_id: str


def get_strategy_config(db: PpcEnterpriseDB) -> StrategyConfigModel:
    saved = db.get_strategy_config("global")
    return StrategyConfigModel(**saved) if saved is not None else StrategyConfigModel()


def get_schedule_config(db: PpcEnterpriseDB) -> ScheduleConfigModel:
    saved = db.get_strategy_config("schedule")
    if saved is not None:
        return ScheduleConfigModel(**saved)
    s = get_settings()
    sites = [x.strip().upper() for x in s.ppc_daily_sites.split(",") if x.strip()] or ["US", "DE"]
    return ScheduleConfigModel(
        enabled=s.ppc_daily_schedule_enabled,
        run_time=s.ppc_daily_run_time,
        timezone=s.ppc_daily_timezone,
        sites=sites,
        erp_mode=s.ppc_daily_erp_mode,
        use_llm=s.ppc_daily_use_llm,
        live_push=s.ppc_daily_live_push,
    )


def save_schedule_config(
    db: PpcEnterpriseDB, cfg: ScheduleConfigModel, updated_by: str
) -> ScheduleConfigModel:
    payload = cfg.model_copy(update={"updated_by": updated_by}).model_dump(mode="json")
    db.save_strategy_config(payload, updated_by=updated_by, key="schedule")
    return ScheduleConfigModel(**payload)


def get_effective_thresholds(db: PpcEnterpriseDB) -> tuple[InspectionThresholds, bool, int]:
    cfg = get_strategy_config(db)
    promo = cfg.promo_mode_enabled
    return (
        InspectionThresholds(
            attribution_delay_days=max(cfg.attribution_delay_days, 5)
            if promo
            else cfg.attribution_delay_days,
            min_clicks=max(cfg.min_clicks, 20) if promo else cfg.min_clicks,
            min_harvest_orders=cfg.min_harvest_orders,
            harvest_max_acos_pct=cfg.harvest_max_acos_pct,
            bid_down_warning_ratio=max(cfg.bid_down_warning_ratio, Decimal("1.10"))
            if promo
            else cfg.bid_down_warning_ratio,
            default_bid_down_pct=cfg.default_bid_down_pct,
            default_target_acos_pct=cfg.default_target_acos_pct,
            spend_stop_multiplier=cfg.spend_stop_multiplier,
            harvest_isolation_enabled=cfg.harvest_isolation_enabled,
        ),
        promo,
        cfg.whitelist_cooldown_days,
    )


def require_role(role: str, allowed_roles: set[str]) -> None:
    norm = role.strip().lower() or "operator"
    if norm not in allowed_roles:
        raise PermissionError(
            f"当前身份 ({norm}) 无权执行该操作，需要角色：{' / '.join(sorted(allowed_roles))}"
        )


@dataclass(frozen=True, slots=True)
class RequestIdentity:
    user_name: str
    role: str
    open_id: str = ""
    allowed_stores: list[str] = field(default_factory=lambda: ["*"])
    authenticated: bool = False
    auth_mode: str = "dev_header"


def resolve_request_identity(
    db: PpcEnterpriseDB,
    *,
    session_token: str = "",
    fallback_role: str = "operator",
    fallback_name: str = "网页端运营",
    app_env: str = "development",
) -> RequestIdentity:
    if session_token.strip():
        sess = db.get_auth_session(session_token.strip())
        if sess is None:
            raise PermissionError("登录会话已失效或不存在，请重新通过飞书企业免登登录")
        return RequestIdentity(
            user_name=str(sess.get("user_name") or fallback_name),
            role=str(sess.get("role") or "operator"),
            open_id=str(sess.get("open_id") or ""),
            allowed_stores=list(sess.get("allowed_stores") or ["default"]),
            authenticated=True,
            auth_mode="session",
        )
    if app_env.strip().lower() == "production":
        raise PermissionError("生产环境要求通过飞书企业免登认证后操作")
    return RequestIdentity(
        user_name=fallback_name.strip() or "网页端运营",
        role=fallback_role.strip().lower() or "operator",
        allowed_stores=["*"],
        authenticated=False,
        auth_mode="dev_header",
    )


def require_store_access(identity: RequestIdentity, store_id: str) -> None:
    target = store_id.strip() or "default"
    allowed = {s.strip() for s in identity.allowed_stores if s.strip()}
    if "*" not in allowed and target not in allowed:
        raise PermissionError(f"当前账号无权操作店铺 `{target}`，请联系管理员授权")


def exchange_feishu_sso_code(code: str) -> dict[str, Any]:
    s = get_settings()
    if not s.feishu_app_id or not s.feishu_app_secret:
        raise RuntimeError("FEISHU_APP_ID 或 FEISHU_APP_SECRET 未配置，无法完成飞书免登。")
    app_resp = httpx.post(
        "https://open.feishu.cn/open-apis/auth/v3/app_access_token/internal",
        json={"app_id": s.feishu_app_id, "app_secret": s.feishu_app_secret},
        timeout=10.0,
    )
    app_resp.raise_for_status()
    app_tok = str(app_resp.json().get("app_access_token") or "")
    if not app_tok:
        raise RuntimeError("获取飞书 app_access_token 失败")
    oidc_resp = httpx.post(
        "https://open.feishu.cn/open-apis/authen/v1/oidc/access_token",
        headers={"Authorization": f"Bearer {app_tok}"},
        json={"grant_type": "authorization_code", "code": code},
        timeout=10.0,
    )
    oidc_resp.raise_for_status()
    oidc = oidc_resp.json()
    if oidc.get("code") != 0:
        raise RuntimeError(f"飞书 OAuth 换取 user_access_token 失败: {oidc.get('msg')}")
    info_resp = httpx.get(
        "https://open.feishu.cn/open-apis/authen/v1/user_info",
        headers={"Authorization": f"Bearer {oidc.get('data', {}).get('access_token', '')}"},
        timeout=10.0,
    )
    info_resp.raise_for_status()
    info = info_resp.json()
    if info.get("code") != 0:
        raise RuntimeError(f"获取飞书用户信息失败: {info.get('msg')}")
    u = info.get("data", {})
    return {
        "open_id": str(u.get("open_id") or ""),
        "user_id": str(u.get("user_id") or ""),
        "name": str(u.get("name") or u.get("en_name") or "飞书运营"),
    }


def create_session_for_feishu_user(
    db: PpcEnterpriseDB, user_info: dict[str, Any]
) -> dict[str, Any]:
    oid = str(user_info.get("open_id") or "")
    perm = db.get_user_permission(oid) if oid else None
    role = str(perm["role"]) if perm else "operator"
    stores = list(perm["allowed_stores"]) if perm else ["default"]
    name = str(user_info.get("name") or (perm["user_name"] if perm else "飞书运营"))
    tok = db.create_auth_session(
        user_name=name,
        role=role,
        open_id=oid,
        user_id=str(user_info.get("user_id") or ""),
        allowed_stores=stores,
    )
    return {
        "session_token": tok,
        "user_name": name,
        "open_id": oid,
        "role": role,
        "allowed_stores": stores,
    }


def resolve_feishu_route(
    *,
    site: str,
    asins: list[str],
    db: PpcEnterpriseDB,
    default_chat_id: str,
    store_id: str = "default",
) -> tuple[str, str, str]:
    rules, site_u, asin_set = (
        db.list_routing_rules(),
        site.strip().upper(),
        {a.upper() for a in asins if a},
    )
    target_store = store_id.strip() or "default"
    store_candidates = [target_store] + (["default"] if target_store != "default" else []) + ["*"]
    for st in store_candidates:
        for r in rules:
            if (
                str(r.get("store_id") or "default") == st
                and r["site"] == site_u
                and str(r["scope_key"]).upper() in asin_set
            ):
                return (
                    str(r["feishu_chat_id"]) or default_chat_id,
                    str(r["owner_name"]),
                    str(r["owner_open_id"]),
                )
        for r in rules:
            if (
                str(r.get("store_id") or "default") == st
                and r["site"] == site_u
                and r["scope_key"] == "*"
            ):
                return (
                    str(r["feishu_chat_id"]) or default_chat_id,
                    str(r["owner_name"]),
                    str(r["owner_open_id"]),
                )
    return default_chat_id, "", ""


def build_feishu_sso_url(redirect_uri: str = "http://127.0.0.1:8100/ppc") -> dict[str, Any]:
    app_id = get_settings().feishu_app_id
    oauth_url = (
        f"https://open.feishu.cn/open-apis/authen/v1/authorize"
        f"?app_id={app_id}&redirect_uri={quote(redirect_uri, safe='')}&state=ppc_workbench"
        if app_id
        else ""
    )
    return {
        "configured": bool(app_id),
        "app_id": app_id,
        "redirect_uri": redirect_uri,
        "oauth_url": oauth_url,
    }


def export_bad_cases_to_evals(db: PpcEnterpriseDB, out_path: Path | None = None) -> dict[str, Any]:
    target = out_path or (EVALS_DIR / "bad_cases_feedback.csv")
    cases = db.list_bad_cases(only_unexported=False)
    target.parent.mkdir(parents=True, exist_ok=True)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["id", "created_at", "site", "search_term", "ai_decision", "operator_reason"])
    for c in cases:
        w.writerow(
            [
                c["id"],
                escape_csv_formula(c["created_at"]),
                escape_csv_formula(c["site"]),
                escape_csv_formula(c["search_term"]),
                escape_csv_formula(c["ai_decision"]),
                escape_csv_formula(c["operator_reason"]),
            ]
        )
    target.write_text("\ufeff" + buf.getvalue(), encoding="utf-8")
    db.mark_bad_cases_exported([int(c["id"]) for c in cases])
    return {"exported_count": len(cases), "file_path": str(target)}


def send_ops_alert(title: str, detail: str, dry_run: bool = True) -> dict[str, Any]:
    s = get_settings()
    try:
        return FeishuAppBot(s.feishu_app_id, s.feishu_app_secret).send_text(
            text=f"🚨【PPC 巡检运维告警】{title}\n详情：{detail}",
            chat_id=s.feishu_chat_id,
            dry_run=dry_run,
        )
    except Exception as exc:
        return {"sent": False, "dry_run": dry_run, "error": str(exc)}


def get_system_diagnostics(db: PpcEnterpriseDB) -> dict[str, Any]:
    """返回脱敏后的系统连接、安全护栏与定时调度自检状态（严禁返回任何密钥/Token）。"""
    s = get_settings()
    sched = get_schedule_config(db)
    lock_path = Path(__file__).resolve().parent / "outputs" / ".scheduler_last_run.json"
    last_run: dict[str, Any] = {}
    if lock_path.exists():
        try:
            loaded = json.loads(lock_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                last_run = loaded
        except Exception:
            last_run = {}

    def _has_key(val: str) -> bool:
        v = val.strip()
        return bool(v) and "replace" not in v and not v.startswith("#")

    return {
        "app_env": s.app_env,
        "default_dry_run": s.default_dry_run,
        "erp": {
            "provider": s.erp_provider,
            "base_url": s.erp_base_url,
            "credentials_configured": _has_key(s.erp_app_id) and _has_key(s.erp_app_secret),
        },
        "llm": {
            "primary_model": s.primary_llm_model,
            "primary_configured": _has_key(s.primary_llm_api_key),
            "fallback_model": s.fallback_llm_model,
            "fallback_configured": _has_key(s.fallback_llm_api_key),
        },
        "dify": {
            "base_url": s.dify_base_url,
            "dataset_configured": _has_key(s.dify_dataset_api_key)
            and bool(s.dify_ppc_dataset_id.strip()),
        },
        "feishu": {
            "bot_configured": _has_key(s.feishu_app_id) and _has_key(s.feishu_app_secret),
            "default_chat_configured": bool(s.feishu_chat_id.strip()),
            "routing_rule_count": len(db.list_routing_rules()),
            "permission_count": len(db.list_user_permissions()),
        },
        "scheduler": {
            "enabled": sched.enabled,
            "run_time": sched.run_time,
            "timezone": sched.timezone,
            "sites": sched.sites,
            "live_push": sched.live_push,
            "last_run": last_run,
        },
    }
