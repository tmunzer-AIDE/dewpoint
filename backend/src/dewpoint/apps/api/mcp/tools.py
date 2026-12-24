# SPDX-License-Identifier: Apache-2.0
"""The tools an agent can call (the MCP design §8.1), by name."""

from dewpoint.apps.api.mcp import catalogue, runs, simulations, workflows
from dewpoint.apps.api.mcp.tool import Tool, ToolError

__all__ = ["TOOLS", "Tool", "ToolError"]

TOOLS: dict[str, Tool] = {
    tool.name: tool for tool in (*catalogue.TOOLS, *workflows.TOOLS, *simulations.TOOLS, *runs.TOOLS)
}
