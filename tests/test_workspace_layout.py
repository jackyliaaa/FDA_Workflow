"""工作区目录骨架与核心规范文件完整性基础校验测试。"""

from pathlib import Path

WORKSPACE_ROOT = Path(__file__).resolve().parent.parent


def test_required_workspace_structure_exists() -> None:
    """确保 FDE 标准统一工作区的核心目录与规范文件齐全。"""
    required_paths = [
        WORKSPACE_ROOT / "AGENTS.md",
        WORKSPACE_ROOT / "FDE_AGENT_WORKFLOW.md",
        WORKSPACE_ROOT / "pyproject.toml",
        WORKSPACE_ROOT / ".env.example",
        WORKSPACE_ROOT / "compose.yaml",
        WORKSPACE_ROOT / "templates" / "SPEC_TEMPLATE.md",
        WORKSPACE_ROOT / "templates" / "USER_SOP_TEMPLATE.md",
        WORKSPACE_ROOT / "templates" / "dify_base_workflow.yml",
        WORKSPACE_ROOT / "shared" / "erp_clients",
        WORKSPACE_ROOT / "shared" / "excel_parsers",
        WORKSPACE_ROOT / "shared" / "domain_rules",
        WORKSPACE_ROOT / "shared" / "feishu_push",
        WORKSPACE_ROOT / "shared" / "dify_sync",
        WORKSPACE_ROOT / "agents",
    ]
    for path in required_paths:
        assert path.exists(), f"Missing required workspace path: {path}"


def test_agents_md_stays_within_line_budget() -> None:
    """AGENTS.md 应保持精简（<= 150 行），避免占用过多上下文窗口。"""
    agents_md = WORKSPACE_ROOT / "AGENTS.md"
    line_count = len(agents_md.read_text(encoding="utf-8").splitlines())
    assert line_count <= 150, f"AGENTS.md exceeds 150 lines: {line_count}"
