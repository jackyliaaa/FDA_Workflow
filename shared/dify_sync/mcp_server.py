"""Read the locally configured Dify app over MCP stdio."""

from typing import Any
from urllib.parse import urlsplit

import httpx
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from shared.config import get_settings

server = FastMCP("Dify PPC")


def _get_app_resource(path: str) -> dict[str, Any]:
    settings = get_settings()
    base_url = settings.dify_base_url.rstrip("/")
    if urlsplit(base_url).hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError("This MCP server connects only to local Dify.")
    if not settings.dify_app_api_key:
        raise ValueError("Set the Dify app API key in the workspace .env.")

    try:
        with httpx.Client(timeout=10, trust_env=False) as client:
            response = client.get(
                f"{base_url}/{path}",
                headers={"Authorization": f"Bearer {settings.dify_app_api_key}"},
            )
            response.raise_for_status()
            result = response.json()
    except httpx.HTTPStatusError as exc:
        raise RuntimeError(f"Dify returned HTTP {exc.response.status_code}.") from None
    except (httpx.RequestError, ValueError):
        raise RuntimeError("Dify did not return a valid response.") from None
    if not isinstance(result, dict):
        raise RuntimeError("Dify returned an unexpected response.")
    return result


@server.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
def get_app_info() -> dict[str, Any]:
    """Read information about the Dify app configured in this workspace."""
    return _get_app_resource("info")


@server.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
def get_workflow_parameters() -> dict[str, Any]:
    """Read the published Dify workflow's input parameters."""
    return _get_app_resource("parameters")


if __name__ == "__main__":
    server.run(transport="stdio")
