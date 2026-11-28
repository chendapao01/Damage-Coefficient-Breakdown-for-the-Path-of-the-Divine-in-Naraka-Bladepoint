"""Stdio MCP server for an Unreal Engine project.

Tool registration does not contact the editor. Editor tools return a
not_connected result when Unreal Editor is closed.
"""

from __future__ import annotations

import logging
import sys
from typing import Any

from mcp.server.fastmcp import FastMCP

from unreal_mcp import editor, project

mcp = FastMCP(
    "unreal-engine",
    instructions=(
        "Inspect an Unreal Engine project on disk and, when the editor is running, "
        "call its Remote Control HTTP API. summarize_uproject and list_project_assets "
        "read files directly. run_python, list_levels, and list_actors return "
        "error not_connected when the editor is closed. editor_status reports that state."
    ),
    log_level="WARNING",
)


@mcp.tool(structured_output=False)
def summarize_uproject() -> dict[str, Any]:
    """Read the configured .uproject and return its engine, modules, and plugins.

    Uses UE_PROJECT_PATH, or a .uproject in the working directory. A running
    Unreal Editor is not required.
    """
    return project.summarize()


@mcp.tool(structured_output=False)
def list_project_assets(subdir: str = "", extension: str = "", limit: int = 200) -> dict[str, Any]:
    """List Content and plugin assets (.uasset and .umap) from disk.

    subdir is a project-relative directory, or a path under Content.
    extension filters to one suffix such as umap. A running editor is not required.
    """
    return project.list_assets(subdir=subdir, extension=extension, limit=limit)


@mcp.tool(structured_output=False)
def editor_status() -> dict[str, Any]:
    """Check whether the editor Remote Control HTTP endpoint is accepting connections.

    Returns error not_connected when Unreal Editor is closed or the plugin is off.
    The endpoint comes from UE_REMOTE_URL (default http://127.0.0.1:30010).
    """
    return editor.editor_status()


@mcp.tool(structured_output=False)
def run_python(code: str, execution_mode: str = "ExecuteFile") -> dict[str, Any]:
    """Run a Python snippet in the Unreal Editor.

    Calls ExecutePythonCommandEx on the Remote Control HTTP API. ExecuteFile runs
    a multi-line script (or a .py path if that file exists on the editor machine).
    ExecuteStatement runs one statement. EvaluateStatement evaluates an expression.
    Returns error not_connected when the editor is closed. The snippet runs with
    the editor's privileges on the machine that hosts the editor.
    """
    return editor.run_python(code, execution_mode=execution_mode)


@mcp.tool(structured_output=False)
def list_levels(limit: int = 200) -> dict[str, Any]:
    """List the open world, its streaming levels, and World assets in the editor.

    Requires a running editor with Remote Control and the Python Editor Script Plugin.
    Returns error not_connected when the editor is closed.
    """
    return editor.list_levels(limit=limit)


@mcp.tool(structured_output=False)
def list_actors(
    name_contains: str = "",
    class_contains: str = "",
    limit: int = 200,
) -> dict[str, Any]:
    """List actors in the level that is open in the editor.

    name_contains and class_contains are case-insensitive substrings.
    Returns error not_connected when the editor is closed.
    """
    return editor.list_actors(
        name_contains=name_contains,
        class_contains=class_contains,
        limit=limit,
    )


def main() -> None:
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
