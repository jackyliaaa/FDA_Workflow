"""工作区统一配置加载模块：基于 pydantic-settings 读取 .env 环境变量。"""

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

WORKSPACE_ROOT = Path(__file__).resolve().parent.parent


class WorkspaceSettings(BaseSettings):
    """跨境 FDE 工作区全局配置。"""

    model_config = SettingsConfigDict(
        env_file=WORKSPACE_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # 1. 运行环境与基础服务配置
    app_env: str = "development"
    tools_api_host: str = "0.0.0.0"
    tools_api_port: int = 8100
    default_dry_run: bool = True

    # 2. 主备大模型 API 配置（支持故障秒切）
    primary_llm_base_url: str = "https://api.deepseek.com"
    primary_llm_api_key: str = ""
    primary_llm_model: str = "deepseek-flash"

    fallback_llm_base_url: str = "https://api.deepseek.com/v1"
    fallback_llm_api_key: str = ""
    fallback_llm_model: str = "deepseek-chat"

    # 3. 私有化 Dify 协同配置
    dify_base_url: str = "http://localhost/v1"
    dify_console_url: str = "http://localhost"
    dify_app_api_key: str = ""
    dify_fba_app_api_key: str = ""
    dify_dataset_api_key: str = ""
    dify_ppc_dataset_id: str = ""

    # 4. 合规 ERP 接口配置
    erp_provider: str = "mock"
    erp_base_url: str = "http://localhost:8000"
    erp_app_id: str = ""
    erp_app_secret: str = ""

    # 5. 飞书应用机器人与多维表格配置
    feishu_app_id: str = ""
    feishu_app_secret: str = ""
    feishu_chat_id: str = ""
    feishu_bitable_app_token: str = ""
    fba_feishu_webhook_url: str = ""
    fba_feishu_webhook_secret: str = ""
    fba_feishu_chat_id: str = ""

    # 6. PPC 每日定时巡检调度配置（写保护默认 dry_run，仅显式开启 live_push 才外发飞书）
    ppc_daily_schedule_enabled: bool = True
    ppc_daily_run_time: str = "08:30"
    ppc_daily_timezone: str = "Asia/Shanghai"
    ppc_daily_sites: str = "US,DE,JP"
    ppc_daily_erp_mode: str = "live"
    ppc_daily_use_llm: bool = True
    ppc_daily_live_push: bool = False
    ppc_default_manager_name: str = ""
    ppc_default_manager_open_id: str = ""


@lru_cache(maxsize=1)
def get_settings() -> WorkspaceSettings:
    """获取缓存的工作区配置实例。"""
    return WorkspaceSettings()
